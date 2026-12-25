"""Views for starting, monitoring and cancelling downloads."""

from __future__ import annotations

import logging

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.db.models import Q
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET, require_POST

from core.services import open_service
from core.services.request_utils import read_payload
from downloads.models import Download, DownloadStatus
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


@require_POST
def retry_playlist_item(request: HttpRequest, task_id: str, item_index: int) -> JsonResponse:
    """Retry one failed playlist item from the queue."""
    record = get_object_or_404(Download, task_id=task_id)
    try:
        task = download_service.retry_record(record, item_index=item_index)
    except download_service.TaskRequestError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    except DuplicateDownloadError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=409)
    return JsonResponse({"ok": True, "task": task.to_dict()}, status=201)


@require_POST
def retry_selected(request: HttpRequest) -> JsonResponse:
    """Queue retries for selected failed tasks and failed playlist items."""
    selections = read_payload(request).get("tasks")
    if not isinstance(selections, list) or not selections:
        return JsonResponse({"ok": False, "error": "Select at least one failed download to retry."}, status=400)
    if len(selections) > 500:
        return JsonResponse({"ok": False, "error": "Too many downloads selected (maximum 500)."}, status=400)

    results = []
    for selection in selections:
        if not isinstance(selection, dict):
            results.append({"ok": False, "error": "Invalid selection."})
            continue
        task_id = selection.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            results.append({"ok": False, "error": "Invalid download task."})
            continue
        record = Download.objects.filter(task_id=task_id).first()
        if record is None:
            results.append({"task_id": task_id, "ok": False, "error": "Download record not found."})
            continue

        item_indices = selection.get("item_indices")
        if item_indices is not None and (
            not isinstance(item_indices, list)
            or not item_indices
            or any(not isinstance(index, int) or isinstance(index, bool) for index in item_indices)
        ):
            results.append({"task_id": task_id, "ok": False, "error": "Invalid playlist video selection."})
            continue

        try:
            task = download_service.retry_record(record, item_indices=item_indices)
        except download_service.TaskRequestError as exc:
            results.append({"task_id": task_id, "ok": False, "error": str(exc)})
        except DuplicateDownloadError as exc:
            results.append({"task_id": task_id, "ok": False, "error": str(exc)})
        else:
            results.append({"task_id": task_id, "ok": True, "retry_task_id": task.task_id})

    return JsonResponse(
        {
            "ok": True,
            "results": results,
            "queued_count": sum(1 for result in results if result["ok"]),
        }
    )


@require_GET
def queue_list(request: HttpRequest) -> JsonResponse:
    """Return all in-process tasks (queued, downloading and just finished)."""
    tasks = get_manager().list_tasks()
    known_ids = {task["task_id"] for task in tasks}
    records = Download.objects.filter(
        Q(status=DownloadStatus.FAILED) | Q(failed_items__gt="")
    )
    records = records.exclude(task_id__in=known_ids).order_by("-created_at")[:500]
    tasks.extend(_record_to_dict(record) for record in records)
    return JsonResponse({"ok": True, "tasks": tasks})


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
        "concurrency": record.concurrency,
        "items": [
            {
                **item,
                "status": DownloadStatus.FAILED,
                "percentage": item.get("percentage") or 0.0,
                "speed": None,
                "eta": None,
            }
            for item in record.get_failed_items()
        ],
        "created_at": record.created_at.timestamp(),
        "finished_at": record.completed_at.timestamp() if record.completed_at else None,
    }
