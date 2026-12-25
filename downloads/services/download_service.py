"""Execution of download tasks with yt-dlp, including persistence.

This module knows how to:

* resolve a user selection into a yt-dlp format selector,
* download a single video (merging with FFmpeg when required),
* download a playlist video by video, continuing past individual failures,
* report real progress through yt-dlp's progress hook, and
* persist the final state to the :class:`~downloads.models.Download` model.

It never blocks a Django view: it runs inside a worker thread owned by
:class:`~downloads.services.download_manager.DownloadManager`.
"""

from __future__ import annotations

import json
import logging
import time
from concurrent.futures import FIRST_COMPLETED, Future, wait
from pathlib import Path
from typing import Any, Optional, TYPE_CHECKING

from django.conf import settings
from django.db import close_old_connections, transaction
from django.utils import timezone

from core.models import Setting
from downloader.services import format_service, playlist_service, youtube_service
from downloads.models import Download, DownloadKind, DownloadStatus
from downloads.services import paths as path_service
from downloads.services import progress_service

if TYPE_CHECKING:  # pragma: no cover - typing only
    from downloads.services.download_manager import DownloadTask

logger = logging.getLogger("downloads")

_MAX_PLAYLIST_ITEMS = 5000


class TaskRequestError(ValueError):
    """Raised when a download request is malformed or not permitted."""


class TaskCancelled(RuntimeError):
    """Raised internally when a task is cancelled by the user."""


class TaskFailed(RuntimeError):
    """Raised internally when a video/playlist download fails."""


# ---------------------------------------------------------------------------
# Request -> task
# ---------------------------------------------------------------------------
def build_task(payload: dict[str, Any], *, kind: Optional[str] = None) -> "DownloadTask":
    """Validate a request payload and build an (unstarted) DownloadTask.

    No network access happens here so the view returns immediately.
    """
    from downloads.services.download_manager import DownloadTask

    url = (payload.get("url") or "").strip()
    try:
        url_info = youtube_service.parse_url(url)
    except youtube_service.UrlValidationError as exc:
        raise TaskRequestError(str(exc)) from exc

    requested_kind = kind or payload.get("kind") or url_info.kind
    if requested_kind not in {DownloadKind.VIDEO, DownloadKind.PLAYLIST}:
        raise TaskRequestError("Unknown download kind.")

    if requested_kind == DownloadKind.VIDEO and url_info.kind == "playlist":
        raise TaskRequestError(
            "That URL is a playlist. Use the playlist downloader instead."
        )
    if requested_kind == DownloadKind.PLAYLIST and url_info.kind == "video":
        raise TaskRequestError("That URL is a single video, not a playlist.")

    # Output directory (validated against the allowed roots).
    raw_output = (payload.get("output_dir") or "").strip()
    try:
        output_dir = path_service.validate_output_directory(raw_output or str(path_service.default_download_root()))
    except path_service.InvalidPathError as exc:
        raise TaskRequestError(str(exc)) from exc

    # Format selection.
    options = _build_format_options(payload)
    options["output_dir"] = str(output_dir)
    options["concurrency"] = _parse_concurrency(payload.get("concurrency", 2))

    # Playlist videos (optional explicit selection).
    videos: list[dict[str, str]] = []
    if requested_kind == DownloadKind.PLAYLIST:
        videos = _normalise_videos(payload.get("videos"))
        options["videos"] = videos
        # Set when retrying a playlist: reuse the folder it was saved in rather
        # than creating a new "Title (2)" folder alongside it.
        reuse = payload.get("reuse_folder")
        if isinstance(reuse, str):
            reuse = reuse.lower() in {"1", "true", "yes", "on"}
        options["reuse_playlist_folder"] = bool(reuse)

    quality_label = options.get("quality_label", "")
    selector_preview = _preview_selector(options)
    task = DownloadTask(
        kind=requested_kind,
        url=url_info.canonical_video_url or url_info.url,
        options=options,
        title=(payload.get("title") or "").strip(),
        playlist_title=(payload.get("playlist_title") or "").strip(),
        total_videos=len(videos) if videos else 1,
        quality=quality_label,
        format_selector=selector_preview,
        concurrency=options["concurrency"],
    )
    if videos:
        for index, video in enumerate(videos, start=1):
            task.add_item(
                index,
                video_id=video.get("id", ""),
                url=video["url"],
                title=video.get("title", ""),
                thumbnail=video.get("thumbnail", ""),
            )
    return task


def _parse_concurrency(raw: Any) -> int:
    """Validate the user-selected playlist limit at the request boundary."""
    if isinstance(raw, bool):
        raise TaskRequestError("Choose 1, 2, or 3 concurrent downloads.")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise TaskRequestError("Choose 1, 2, or 3 concurrent downloads.") from exc
    if str(raw).strip() not in {"1", "2", "3"}:
        raise TaskRequestError("Choose 1, 2, or 3 concurrent downloads.")
    return value


def _build_format_options(payload: dict[str, Any]) -> dict[str, Any]:
    """Turn the requested format/quality into yt-dlp options."""
    mode = (payload.get("format_mode") or "preset").strip()
    options: dict[str, Any] = {"format_mode": mode}

    if mode == "selector":
        selector = str(payload.get("selector") or "").strip()
        if not selector:
            raise TaskRequestError("A format selector is required.")
        audio_only = bool(payload.get("audio_only"))
        options.update(
            {
                "selector": selector,
                "audio_only": audio_only,
                "quality_label": str(payload.get("quality_label") or selector),
            }
        )
        return options

    if mode == "audio":
        options.update({"preset": "audio", "audio_only": True, "quality_label": "Audio only"})
        return options

    if mode == "format":
        # Validate at the request boundary so malformed/selector-injection
        # values produce a clear 400 instead of reaching yt-dlp.
        try:
            format_id = format_service.validate_format_id(payload.get("format_id"), what="format")
            raw_audio = str(payload.get("audio_format_id") or "").strip()
            audio_format_id = (
                format_service.validate_format_id(raw_audio, what="audio format") if raw_audio else ""
            )
        except format_service.FormatSelectionError as exc:
            raise TaskRequestError(str(exc)) from exc
        has_audio = payload.get("has_audio")
        if isinstance(has_audio, str):
            has_audio = has_audio.lower() in {"true", "1", "yes"}
        options.update(
            {
                "format_id": format_id,
                "has_audio": has_audio if isinstance(has_audio, bool) else None,
                # Optional explicit audio track for video-only formats. Empty
                # means "merge in the best available audio".
                "audio_format_id": audio_format_id,
                "quality_label": str(payload.get("quality_label") or format_id),
            }
        )
        return options

    preset_key = str(payload.get("preset") or payload.get("quality") or "best").strip()
    definition = next((p for p in format_service.PRESET_DEFINITIONS if p["key"] == preset_key), None)
    if definition is None:
        raise TaskRequestError(f"Unknown quality preset: {preset_key!r}.")
    options.update(
        {
            "preset": preset_key,
            "audio_only": definition.get("audio_only", False),
            "quality_label": definition["label"],
        }
    )
    if preset_key == "best_mp4":
        options["merge_output_format"] = "mp4"
    return options


def _preview_selector(options: dict[str, Any]) -> str:
    """Best-effort selector for display before the worker resolves it."""
    if options.get("selector"):
        return str(options["selector"])
    mode = options.get("format_mode")
    if mode == "audio":
        return "bestaudio/best"
    if mode == "preset":
        definition = next(
            (p for p in format_service.PRESET_DEFINITIONS if p["key"] == options.get("preset")),
            None,
        )
        return definition["selector"] if definition else ""
    if mode == "format":
        format_id = str(options.get("format_id") or "")
        if not format_id:
            return ""
        if options.get("has_audio") is True:
            return format_id
        if options.get("has_audio") is False:
            try:
                return format_service.merge_selector(format_id, options.get("audio_format_id"))
            except format_service.FormatSelectionError:
                return format_id
    return ""


def _normalise_videos(raw: Any) -> list[dict[str, str]]:
    """Validate and normalise a playlist selection list."""
    if not raw:
        return []
    if not isinstance(raw, list):
        raise TaskRequestError("The list of selected videos is invalid.")
    if len(raw) > _MAX_PLAYLIST_ITEMS:
        raise TaskRequestError(f"Too many videos selected (max {_MAX_PLAYLIST_ITEMS}).")

    videos: list[dict[str, str]] = []
    for entry in raw:
        if isinstance(entry, str):
            candidate = entry
            title = ""
            video_id = ""
        elif isinstance(entry, dict):
            candidate = str(entry.get("url") or "")
            title = str(entry.get("title") or "")
            video_id = str(entry.get("id") or "")
        else:
            continue
        if not candidate:
            continue
        try:
            info = youtube_service.parse_url(candidate)
        except youtube_service.UrlValidationError:
            continue
        if info.kind != "video":
            continue
        thumbnail = str(entry.get("thumbnail") or "") if isinstance(entry, dict) else ""
        videos.append(
            {
                "url": info.canonical_video_url or candidate,
                "id": info.video_id or video_id,
                "title": title,
                "thumbnail": thumbnail,
            }
        )
    if not videos:
        raise TaskRequestError("No valid videos were selected.")
    return videos


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------
def persist_task(task: "DownloadTask") -> None:
    """Create or update the database record for a task."""
    close_old_connections()
    snapshot = task.to_dict()
    failed_items = [item for item in snapshot["items"] if item.get("error")]
    completed_at = None
    if snapshot["status"] in {
        DownloadStatus.COMPLETED,
        DownloadStatus.FAILED,
        DownloadStatus.CANCELLED,
    }:
        completed_at = timezone.now()

    defaults: dict[str, Any] = {
        "kind": snapshot["kind"],
        "url": snapshot["url"],
        "title": snapshot["title"] or "",
        "playlist_title": snapshot["playlist_title"] or "",
        "output_path": snapshot["output_path"] or "",
        "output_directory": str(task.options.get("output_dir") or ""),
        "format_selector": snapshot["format_selector"] or "",
        "quality": snapshot["quality"] or "",
        "status": snapshot["status"],
        "concurrency": snapshot["concurrency"],
        "retry_of_id": task.retry_of_id,
        "total_videos": snapshot["total_videos"],
        "completed_videos": snapshot["completed_videos"],
        "error_message": (snapshot["error"] or "")[:5000],
        "failed_items": json.dumps(failed_items, ensure_ascii=False)[:20000] if failed_items else "",
    }
    with transaction.atomic():
        record, _ = Download.objects.update_or_create(task_id=snapshot["task_id"], defaults=defaults)
        if completed_at and record.completed_at is None:
            record.completed_at = completed_at
            record.save(update_fields=["completed_at"])
    close_old_connections()


def retry_record(
    record: Download,
    *,
    item_index: Optional[int] = None,
    item_indices: Optional[list[int]] = None,
) -> "DownloadTask":
    """Queue a retry linked to its source record, optionally for failed playlist items."""
    from downloads.services.download_manager import (
        DuplicateDownloadError,
        get_manager,
    )

    if record.status in {
        DownloadStatus.QUEUED,
        DownloadStatus.DOWNLOADING,
        DownloadStatus.PROCESSING,
    }:
        raise TaskRequestError("This download is still active and cannot be retried yet.")
    if record.status not in {DownloadStatus.FAILED, DownloadStatus.CANCELLED} and not record.get_failed_items():
        raise TaskRequestError("This download has no failed videos to retry.")

    payload: dict[str, Any] = {
        "kind": record.kind,
        "url": record.url,
        "output_dir": record.output_directory,
        "format_mode": "selector",
        "selector": record.format_selector,
        "audio_only": record.quality == "Audio only",
        "quality_label": record.quality,
        "title": record.title,
        "playlist_title": record.playlist_title,
        "concurrency": record.concurrency,
    }

    if record.kind == DownloadKind.PLAYLIST:
        failed = record.get_failed_items()
        if item_index is not None and item_indices is not None:
            raise TaskRequestError("Choose one playlist item or a list of items, not both.")
        if item_indices is not None:
            requested_indices = {str(index) for index in item_indices}
            failed_by_index = {
                str(item.get("index", "")): item
                for item in failed
                if item.get("url")
            }
            if (
                not requested_indices
                or len(requested_indices) != len(item_indices)
                or not requested_indices.issubset(failed_by_index)
            ):
                raise TaskRequestError("One or more selected playlist videos are not marked as failed.")
            failed = [failed_by_index[str(index)] for index in item_indices]
        elif item_index is not None:
            failed = [
                item
                for item in failed
                if str(item.get("index", "")) == str(item_index)
            ]
            if not failed or not failed[0].get("url"):
                raise TaskRequestError("That playlist video is not marked as failed.")
        elif failed:
            failed = [item for item in failed if item.get("url")]

        if failed:
            payload["videos"] = failed

        folder = Path(record.output_path) if record.output_path else None
        if folder and folder.is_dir():
            payload["output_dir"] = str(folder)
            payload["reuse_folder"] = True
    elif item_index is not None or item_indices is not None:
        raise TaskRequestError("Individual videos cannot be selected from this download.")

    task = build_task(payload, kind=record.kind)
    task.retry_of_id = record.pk
    persist_task(task)
    try:
        get_manager().submit(task)
    except DuplicateDownloadError:
        Download.objects.filter(task_id=task.task_id).delete()
        raise
    except Exception:
        Download.objects.filter(task_id=task.task_id).delete()
        raise
    return task


def mark_failed(task: "DownloadTask", message: str) -> None:
    task.update(
        status=DownloadStatus.FAILED,
        error=message[:2000],
        speed=None,
        eta=None,
        finished_at=time.time(),
        current_video=None,
    )
    persist_task(task)
    logger.warning("Task %s failed: %s", task.task_id, message)


def mark_cancelled(task: "DownloadTask") -> None:
    task.update(
        status=DownloadStatus.CANCELLED,
        speed=None,
        eta=None,
        finished_at=time.time(),
        current_video=None,
    )
    persist_task(task)
    logger.info("Task %s cancelled", task.task_id)


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------
def execute_task(task: "DownloadTask") -> None:
    """Entry point invoked by the manager worker thread."""
    close_old_connections()
    try:
        output_dir = path_service.resolve_output_directory(task.options.get("output_dir"))
        task.options["output_dir"] = str(output_dir)
        if task.kind == DownloadKind.PLAYLIST:
            _run_playlist(task, output_dir)
        else:
            _run_video(task, output_dir)
    except TaskCancelled:
        mark_cancelled(task)
    except TaskFailed as exc:
        mark_failed(task, str(exc))
    except path_service.InvalidPathError as exc:
        mark_failed(task, f"Invalid output directory: {exc}")
    except Exception as exc:  # pragma: no cover - defensive
        logger.exception("Task %s crashed", task.task_id)
        mark_failed(task, f"Unexpected error: {exc}")
    finally:
        close_old_connections()


def _run_video(task: "DownloadTask", output_dir: Path) -> None:
    task.update(status=DownloadStatus.DOWNLOADING)
    persist_task(task)
    selector = _resolve_selector(task)
    from downloads.services.download_manager import get_manager

    title, path = get_manager().submit_video(
        _download_one, task, task.url, output_dir, selector
    ).result()
    task.update(
        title=title or task.title,
        output_path=str(path) if path else "",
        output_directory=str(output_dir),
        percentage=100.0,
        completed_videos=1,
        total_videos=1,
        status=DownloadStatus.COMPLETED,
        speed=None,
        eta=None,
        finished_at=time.time(),
        current_video=None,
    )
    persist_task(task)
    logger.info("Task %s completed: %s", task.task_id, path)


def _run_playlist(task: "DownloadTask", output_dir: Path) -> None:
    videos = task.options.get("videos") or []
    if not videos:
        # "Entire playlist": use a lightweight flat listing to enumerate videos.
        task.update(status=DownloadStatus.DOWNLOADING, title=task.playlist_title)
        persist_task(task)
        try:
            data = playlist_service.extract_playlist(task.url, limit=0)
        except youtube_service.MetadataError as exc:
            raise TaskFailed(str(exc)) from exc
        videos = [
            {
                "url": entry["url"],
                "id": entry.get("id") or "",
                "title": entry.get("title") or "",
                "thumbnail": entry.get("thumbnail") or "",
            }
            for entry in data.get("entries", [])
            if entry.get("available") and entry.get("url")
        ]
        task.update(playlist_title=data.get("title") or task.playlist_title, url=task.url)
        task.reset_items(
            [
                {
                    "index": index,
                    "id": video["id"],
                    "url": video["url"],
                    "title": video["title"],
                    "thumbnail": video.get("thumbnail") or "",
                    "status": DownloadStatus.QUEUED,
                    "percentage": 0.0,
                    "speed": None,
                    "eta": None,
                    "error": "",
                }
                for index, video in enumerate(videos, start=1)
            ]
        )
    else:
        task.update(status=DownloadStatus.DOWNLOADING)

    if not videos:
        raise TaskFailed("No downloadable videos were found in this playlist.")

    # Every playlist download gets its own folder inside the configured output
    # directory (named after the playlist title, never overwriting an existing
    # one). Playlist videos are never written directly into the base directory.
    playlist_folder = _resolve_playlist_folder(task, output_dir)
    task.update(output_path=str(playlist_folder))

    task.update(total_videos=len(videos), completed_videos=0, percentage=0.0)
    persist_task(task)

    selector = _resolve_selector(task)
    total = len(videos)
    failures: list[dict[str, str]] = []
    from downloads.services.download_manager import get_manager

    manager = get_manager()
    waiting = list(enumerate(videos, start=1))
    in_flight: dict[Future[tuple[str, Optional[Path]]], tuple[int, dict[str, str]]] = {}

    while waiting or in_flight:
        if task.is_cancelled:
            for future, (index, _video) in list(in_flight.items()):
                if future.cancel():
                    task.update_item(index, status=DownloadStatus.CANCELLED, speed=None, eta=None)
                    del in_flight[future]
            for index, _video in waiting:
                task.update_item(index, status=DownloadStatus.CANCELLED)
            waiting.clear()
            while in_flight:
                done, _ = wait(in_flight, return_when=FIRST_COMPLETED)
                for future in done:
                    index, _video = in_flight.pop(future)
                    try:
                        future.result()
                    except Exception:
                        pass
                    task.update_item(index, status=DownloadStatus.CANCELLED, speed=None, eta=None)
            raise TaskCancelled("Cancelled by user")

        while waiting and len(in_flight) < task.concurrency:
            index, video = waiting.pop(0)
            task.update(status=DownloadStatus.DOWNLOADING)
            task.update_item(
                index,
                status=DownloadStatus.DOWNLOADING,
                percentage=0.0,
                speed=None,
                eta=None,
                error="",
            )
            future = manager.submit_video(
                _download_one,
                task,
                video["url"],
                playlist_folder,
                selector,
                item_index=index,
            )
            in_flight[future] = (index, video)

        if not in_flight:
            continue
        done, _ = wait(in_flight, return_when=FIRST_COMPLETED)
        for future in done:
            index, video = in_flight.pop(future)
            try:
                title, _path = future.result()
            except TaskCancelled:
                task.update_item(index, status=DownloadStatus.CANCELLED, speed=None, eta=None)
                continue
            except Exception as exc:
                message = str(exc) if isinstance(exc, TaskFailed) else _friendly_error(exc)
                if task.is_cancelled:
                    task.update_item(index, status=DownloadStatus.CANCELLED, speed=None, eta=None)
                    continue
                failures.append(
                    {
                        "index": str(index),
                        "url": video["url"],
                        "title": video.get("title") or "",
                        "thumbnail": video.get("thumbnail") or "",
                        "error": message[:500],
                    }
                )
                task.update_item(
                    index,
                    status=DownloadStatus.FAILED,
                    error=message[:500],
                    speed=None,
                    eta=None,
                )
                logger.warning("Playlist item %s failed: %s", index, message)
            else:
                task.update_item(
                    index,
                    status=DownloadStatus.COMPLETED,
                    percentage=100.0,
                    title=title or video.get("title"),
                    speed=None,
                    eta=None,
                    error="",
                )

    completed = task.to_dict()["completed_videos"]

    # Finalise. Partial success counts as completed but keeps failed items so
    # they can be retried individually from the history page.
    status = DownloadStatus.COMPLETED if completed else DownloadStatus.FAILED
    error_message = ""
    if failures and completed:
        error_message = f"{len(failures)} of {total} video(s) failed. You can retry the failed videos."
    elif failures:
        error_message = f"All {total} video(s) failed. First error: {failures[0]['error']}"

    task.update(
        status=status,
        completed_videos=completed,
        total_videos=total,
        percentage=100.0 if completed == total else round(completed / total * 100, 1),
        error=error_message,
        output_path=str(playlist_folder),
        output_directory=str(playlist_folder),
        speed=None,
        eta=None,
        finished_at=time.time(),
        current_video=None,
    )
    persist_task(task)
    logger.info(
        "Playlist task %s finished: %s/%s completed in %s",
        task.task_id,
        completed,
        total,
        playlist_folder,
    )


def _resolve_playlist_folder(task: "DownloadTask", output_dir: Path) -> Path:
    """Return the folder a playlist should be downloaded into.

    A new, uniquely named folder is created under ``output_dir`` (named after
    the playlist title). When the task is a retry of an existing playlist its
    previously recorded folder is reused instead of creating a second folder.

    The folder path is stored on ``task.options['output_dir']`` so it is the
    directory persisted alongside the download record.
    """
    if task.options.get("reuse_playlist_folder"):
        folder = path_service.validate_output_directory(str(output_dir))
    else:
        title = task.playlist_title or task.title or "Playlist"
        try:
            folder = path_service.create_playlist_directory(output_dir, title)
        except path_service.InvalidPathError as exc:
            raise TaskFailed(f"Could not create the playlist folder: {exc}") from exc
    task.options["output_dir"] = str(folder)
    logger.info("Playlist %s downloads into %s", task.task_id, folder)
    return folder


def _download_one(
    task: "DownloadTask",
    url: str,
    output_dir: Path,
    selector: str,
    *,
    item_index: Optional[int] = None,
) -> tuple[str, Optional[Path]]:
    """Download a single video and return ``(title, final_path)``."""
    import yt_dlp  # local import keeps module import light for the request path

    options = _build_ydl_options(task, output_dir, selector, item_index=item_index)
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=True)
    except yt_dlp.utils.DownloadCancelled as exc:
        raise TaskCancelled(str(exc) or "Cancelled by user") from exc
    except yt_dlp.utils.DownloadError as exc:
        # A cancel requested during the media download (or during the FFmpeg
        # merge that follows) surfaces as a DownloadError; report it as a
        # cancellation so the UI does not show a spurious failure.
        if task.is_cancelled:
            raise TaskCancelled("Cancelled by user") from exc
        raise TaskFailed(_friendly_error(exc)) from exc
    except Exception as exc:  # pragma: no cover - defensive
        raise TaskFailed(f"Unexpected download error: {exc}") from exc

    if task.is_cancelled:
        raise TaskCancelled("Cancelled by user")
    if not info:
        raise TaskFailed("No media information was returned.")

    title = info.get("title") or ""
    path = _final_path(info)
    return title, path


def _final_path(info: dict[str, Any]) -> Optional[Path]:
    """Determine the final file path produced by a download."""
    for requested in info.get("requested_downloads") or []:
        candidate = requested.get("filepath")
        if candidate:
            return Path(candidate)
    candidate = info.get("filepath") or info.get("_filename")
    return Path(candidate) if candidate else None


def _resolve_selector(task: "DownloadTask") -> str:
    """Resolve a task's format selection into a yt-dlp format selector."""
    options = task.options
    if options.get("selector"):
        return str(options["selector"])

    mode = options.get("format_mode")
    if mode == "audio":
        selector = "bestaudio/best"
    elif mode == "preset":
        definition = next(
            (p for p in format_service.PRESET_DEFINITIONS if p["key"] == options.get("preset")),
            None,
        )
        if definition is None:
            raise TaskFailed(f"Unknown quality preset: {options.get('preset')!r}")
        selector = definition["selector"]
    elif mode == "format":
        try:
            selector = _selector_for_format_id(
                options.get("format_id", ""),
                options.get("has_audio"),
                task.url,
                options.get("audio_format_id"),
            )
        except format_service.FormatSelectionError as exc:
            raise TaskFailed(str(exc)) from exc
    else:
        raise TaskFailed("No format selection was provided.")

    task.update(format_selector=selector)
    options["selector"] = selector
    return selector


def _selector_for_format_id(
    format_id: str,
    has_audio: Optional[bool],
    url: str,
    audio_format_id: Optional[str] = None,
) -> str:
    """Build a selector for a specific format id, merging audio when needed.

    ``audio_format_id`` (when given) selects the exact audio track to merge with
    a video-only format; otherwise the best available audio is used.
    """
    if not format_id:
        raise TaskFailed("No format was selected.")
    if has_audio is True:
        return format_id
    if has_audio is False:
        # Video-only format: merge the chosen (or best) audio with FFmpeg.
        return format_service.merge_selector(format_id, audio_format_id)
    # Unknown: inspect the format list from yt-dlp to decide.
    import yt_dlp

    try:
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True}) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:  # pragma: no cover - network dependent
        raise TaskFailed(f"Could not inspect the selected format: {exc}") from exc
    match = next((f for f in (info.get("formats") or []) if str(f.get("format_id")) == str(format_id)), None)
    if match is None:
        raise TaskFailed(f"Format {format_id!r} is not available for this video.")
    has_audio = (match.get("acodec") or "none") not in ("none", None)
    if has_audio:
        return format_id
    return format_service.merge_selector(format_id, audio_format_id)


def _build_ydl_options(
    task: "DownloadTask",
    output_dir: Path,
    selector: str,
    *,
    item_index: Optional[int] = None,
) -> dict[str, Any]:
    """Build the yt-dlp options for a single download."""
    options = task.options
    outtmpl = str(output_dir / "%(title)s [%(id)s].%(ext)s")

    ydl_options: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "skip_download": False,
        "outtmpl": outtmpl,
        "format": selector,
        "noplaylist": True,
        "ignoreerrors": False,
        "retries": 5,
        "fragment_retries": 5,
        "socket_timeout": settings.YTDLP_SOCKET_TIMEOUT,
        "windowsfilenames": True,  # guarantee Windows-safe file names
        "overwrites": False,
        "continuedl": True,
        "concurrent_fragment_downloads": 4,
        "allow_unplayable_formats": False,
        "nocheckcertificate": False,
        "progress_hooks": [_make_progress_hook(task, item_index)],
        "postprocessor_hooks": [_make_postprocessor_hook(task, item_index)],
    }

    merge_format = options.get("merge_output_format")
    if merge_format and not options.get("audio_only"):
        ydl_options["merge_output_format"] = merge_format

    ffmpeg_path = _ffmpeg_location()
    if ffmpeg_path:
        ydl_options["ffmpeg_location"] = ffmpeg_path

    return ydl_options


def _ffmpeg_location() -> Optional[str]:
    """Return a configured FFmpeg path, if the user set one."""
    try:
        setting = Setting.load()
    except Exception:  # pragma: no cover - before migrations
        return None
    path = (setting.ffmpeg_path or "").strip()
    if path and Path(path).exists():
        return path
    return None


def _make_progress_hook(task: "DownloadTask", item_index: Optional[int] = None):
    """Create a yt-dlp progress hook that updates the task and handles cancel."""
    import yt_dlp

    def hook(data: dict[str, Any]) -> None:
        if task.is_cancelled:
            raise yt_dlp.utils.DownloadCancelled("Cancelled by user")

        snapshot = progress_service.snapshot_from_hook(data)
        status = snapshot["status"]

        if status == "downloading":
            if item_index is not None:
                task.update_item(
                    item_index,
                    status=DownloadStatus.DOWNLOADING,
                    percentage=round(snapshot["percentage"] or 0.0, 1),
                    speed=snapshot["speed"],
                    eta=snapshot["eta"],
                )
                task.update(status=DownloadStatus.DOWNLOADING)
                return
            overall = _overall_percentage(task, snapshot["percentage"])
            task.update(
                status=DownloadStatus.DOWNLOADING,
                percentage=overall,
                speed=snapshot["speed"],
                eta=snapshot["eta"],
                downloaded_bytes=snapshot["downloaded_bytes"] or 0,
                total_bytes=snapshot["total_bytes"],
            )
        elif status == "finished":
            if item_index is not None:
                task.update_item(item_index, percentage=100.0, speed=None, eta=None)
                task.update(status=DownloadStatus.PROCESSING)
                return
            # The media download finished; yt-dlp may still merge with FFmpeg.
            task.update(status=DownloadStatus.PROCESSING, speed=None, eta=None)

    return hook


def _make_postprocessor_hook(task: "DownloadTask", item_index: Optional[int] = None):
    """Flag the processing (merge/post-process) phase for the UI."""

    def hook(_data: dict[str, Any]) -> None:
        if not task.is_cancelled:
            if item_index is not None:
                task.update_item(item_index, speed=None, eta=None)
            task.update(status=DownloadStatus.PROCESSING, speed=None, eta=None)

    return hook


def _overall_percentage(task: "DownloadTask", current: Optional[float]) -> Optional[float]:
    """Compute an overall percentage across a playlist task."""
    if task.kind != DownloadKind.PLAYLIST or not task.total_videos:
        return current
    total = task.total_videos
    base = task.completed_videos / total * 100.0
    step = (current or 0.0) / total
    return round(min(99.9, base + step), 1)


def _friendly_error(exc: Exception) -> str:
    """Convert a yt-dlp error into a concise, user-facing message."""
    message = str(exc)
    lowered = message.lower()
    if "ffmpeg" in lowered and ("not found" in lowered or "not installed" in lowered):
        return (
            "FFmpeg is required to merge separate video and audio streams but was "
            "not found. Install FFmpeg or select a format that already contains audio."
        )
    if "requested format is not available" in lowered or "requested formats are not available" in lowered:
        return (
            "The selected format or quality is not available for this video. "
            "Pick a different format from the format list, or choose another quality preset."
        )
    if "private video" in lowered:
        return "This video is private."
    if "unavailable" in lowered or "not available" in lowered:
        return "This video is unavailable."
    if "members-only" in lowered or "members only" in lowered:
        return "This video is restricted to channel members."
    return message.replace("ERROR:", "").strip() or "Download failed."
