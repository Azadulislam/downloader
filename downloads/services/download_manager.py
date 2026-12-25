"""Thread-based download manager.

A single central manager owns a small, fixed pool of worker threads and a FIFO
queue of pending tasks. This avoids creating an uncontrolled thread per request
and keeps all shared state behind a lock. No Celery, Redis or external broker is
involved.

Public surface:

* :class:`DownloadTask` - in-memory state for one download (video or playlist).
* :class:`DownloadManager` - queue, workers, registration and cancellation.
* :func:`get_manager` - process-wide singleton accessor.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Optional

from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

from downloads.models import Download, DownloadStatus

logger = logging.getLogger("downloads")


class DuplicateDownloadError(RuntimeError):
    """Raised when the same URL is already queued or downloading."""


_FINISHED_STATUSES = {
    DownloadStatus.COMPLETED,
    DownloadStatus.FAILED,
    DownloadStatus.CANCELLED,
}

# Statuses that can only make progress while a worker thread is alive. After a
# process restart nothing is left to move them forward, so they are recovered
# instead of being shown as permanently "in progress".
_IN_FLIGHT_STATUSES = (
    DownloadStatus.QUEUED,
    DownloadStatus.DOWNLOADING,
    DownloadStatus.PROCESSING,
)

INTERRUPTED_MESSAGE = "Interrupted by an application restart before it finished."
MAX_CONCURRENT_VIDEOS = 3


class DownloadTask:
    """Thread-safe, in-memory state of a single download task."""

    def __init__(
        self,
        *,
        kind: str,
        url: str,
        options: Optional[dict[str, Any]] = None,
        title: str = "",
        playlist_title: str = "",
        total_videos: int = 1,
        quality: str = "",
        format_selector: str = "",
        concurrency: int = 2,
        retry_of_id: Optional[int] = None,
        task_id: Optional[str] = None,
    ) -> None:
        self.task_id = task_id or uuid.uuid4().hex
        self.kind = kind
        self.url = url
        self.options = options or {}
        self.title = title
        self.playlist_title = playlist_title
        self.quality = quality
        self.format_selector = format_selector
        self.concurrency = min(MAX_CONCURRENT_VIDEOS, max(1, int(concurrency)))
        self.retry_of_id = retry_of_id
        self.total_videos = max(1, total_videos)

        self.status = DownloadStatus.QUEUED
        self.percentage: Optional[float] = 0.0
        self.speed: Optional[str] = None
        self.eta: Optional[str] = None
        self.downloaded_bytes = 0
        self.total_bytes: Optional[int] = None
        self.current_video: Optional[dict[str, Any]] = None
        self.completed_videos = 0
        self.error = ""
        self.output_path = ""
        self.created_at = time.time()
        self.finished_at: Optional[float] = None

        # Per-video state for playlist tasks (kept small: no big metadata blobs).
        self.items: list[dict[str, Any]] = []

        self._cancel_event = threading.Event()
        self._lock = threading.RLock()

    # -- locking helpers ---------------------------------------------------
    def update(self, **fields: Any) -> None:
        with self._lock:
            for key, value in fields.items():
                setattr(self, key, value)

    def add_item(
        self,
        index: int,
        *,
        video_id: str = "",
        url: str = "",
        title: str = "",
        thumbnail: str = "",
    ) -> None:
        with self._lock:
            self.items.append(
                {
                    "index": index,
                    "id": video_id,
                    "url": url,
                    "title": title,
                    "thumbnail": thumbnail,
                    "status": DownloadStatus.QUEUED,
                    "percentage": 0.0,
                    "speed": None,
                    "eta": None,
                    "error": "",
                }
            )

    def reset_items(self, items: list[dict[str, Any]]) -> None:
        """Replace the per-video item list (playlist enumeration)."""
        with self._lock:
            self.items = items

    def update_item(self, index: int, **fields: Any) -> None:
        with self._lock:
            for item in self.items:
                if item["index"] == index:
                    item.update(fields)
                    self.completed_videos = sum(
                        candidate["status"] == DownloadStatus.COMPLETED
                        for candidate in self.items
                    )
                    if self.items:
                        progress = sum(
                            100.0
                            if candidate["status"] == DownloadStatus.COMPLETED
                            else (
                                float(candidate.get("percentage") or 0.0)
                                if candidate["status"] == DownloadStatus.DOWNLOADING
                                else 0.0
                            )
                            for candidate in self.items
                        )
                        average = progress / len(self.items)
                        self.percentage = round(min(99.9, average), 1)
                    return

    # -- cancellation ------------------------------------------------------
    def cancel(self) -> None:
        self._cancel_event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    @property
    def is_finished(self) -> bool:
        with self._lock:
            return self.status in _FINISHED_STATUSES

    # -- snapshots ---------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable snapshot of the task state."""
        with self._lock:
            return {
                "task_id": self.task_id,
                "kind": self.kind,
                "url": self.url,
                "title": self.title or (self.current_video or {}).get("title", ""),
                "playlist_title": self.playlist_title,
                "status": self.status,
                "percentage": round(self.percentage or 0.0, 1) if self.percentage is not None else None,
                "speed": self.speed,
                "eta": self.eta,
                "downloaded_bytes": self.downloaded_bytes,
                "total_bytes": self.total_bytes,
                "current_video": self.current_video,
                "completed_videos": self.completed_videos,
                "total_videos": self.total_videos,
                "error": self.error,
                "output_path": self.output_path,
                "quality": self.quality,
                "format_selector": self.format_selector,
                "concurrency": self.concurrency,
                "retry_of_id": self.retry_of_id,
                "items": [dict(item) for item in self.items],
                "created_at": self.created_at,
                "finished_at": self.finished_at,
            }


class DownloadManager:
    """Central, thread-safe queue with a small fixed worker pool."""

    def __init__(self, max_workers: Optional[int] = None) -> None:
        configured = getattr(settings, "DOWNLOAD_MAX_CONCURRENT", 1) or 1
        self._max_workers = min(MAX_CONCURRENT_VIDEOS, max(1, int(max_workers or configured)))
        self._queue: "queue.Queue[Optional[str]]" = queue.Queue()
        self._tasks: dict[str, DownloadTask] = {}
        self._active_ids: set[str] = set()
        self._workers: list[threading.Thread] = []
        self._lock = threading.RLock()
        self._shutdown = threading.Event()
        self._video_executor = ThreadPoolExecutor(
            max_workers=MAX_CONCURRENT_VIDEOS,
            thread_name_prefix="download-video",
        )

    # -- registration ------------------------------------------------------
    def submit(self, task: DownloadTask) -> DownloadTask:
        """Register and enqueue a task; raise on duplicate active URLs."""
        with self._lock:
            if self._shutdown.is_set():
                raise RuntimeError("The download manager is shutting down.")
            duplicate = self._find_active_by_url(task.url)
            if duplicate is not None:
                raise DuplicateDownloadError(
                    f"This URL is already being downloaded (task {duplicate.task_id})."
                )
            self._tasks[task.task_id] = task
            self._ensure_workers()
        self._queue.put(task.task_id)
        logger.info("Queued task %s (%s) %s", task.task_id, task.kind, task.url)
        return task

    def submit_video(self, function: Any, *args: Any, **kwargs: Any) -> Future[Any]:
        """Submit one video to the shared, process-wide bounded download pool."""
        with self._lock:
            if self._shutdown.is_set():
                raise RuntimeError("The download manager is shutting down.")
            return self._video_executor.submit(function, *args, **kwargs)

    def _find_active_by_url(self, url: str) -> Optional[DownloadTask]:
        for existing in self._tasks.values():
            if existing.url == url and not existing.is_finished:
                return existing
        return None

    def _ensure_workers(self) -> None:
        with self._lock:
            while len(self._workers) < self._max_workers and not self._shutdown.is_set():
                worker = threading.Thread(
                    target=self._worker_loop,
                    name=f"download-worker-{len(self._workers) + 1}",
                    daemon=True,
                )
                self._workers.append(worker)
                worker.start()

    # -- worker ------------------------------------------------------------
    def _worker_loop(self) -> None:
        while not self._shutdown.is_set():
            try:
                task_id = self._queue.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                if task_id is None:
                    return
                self._run_task(task_id)
            except Exception:  # pragma: no cover - last-resort guard
                logger.exception("Worker failed while processing %s", task_id)
            finally:
                with self._lock:
                    self._active_ids.discard(task_id)
                self._queue.task_done()

    def _run_task(self, task_id: str) -> None:
        task = self.get(task_id)
        if task is None:
            return
        if task.status != DownloadStatus.QUEUED:
            # Cancelled (or otherwise finalised) while waiting in the queue.
            return
        with self._lock:
            self._active_ids.add(task_id)

        from downloads.services import download_service  # local import avoids cycles

        try:
            download_service.execute_task(task)
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("Task %s crashed", task_id)
            download_service.mark_failed(task, f"Unexpected error: {exc}")

    # -- queries -----------------------------------------------------------
    def get(self, task_id: str) -> Optional[DownloadTask]:
        with self._lock:
            return self._tasks.get(task_id)

    def list_tasks(self, limit: Optional[int] = None) -> list[dict[str, Any]]:
        with self._lock:
            snapshots = [task.to_dict() for task in self._tasks.values()]
        snapshots.sort(key=lambda item: item["created_at"], reverse=True)
        return snapshots[:limit] if limit else snapshots

    def active_count(self) -> int:
        with self._lock:
            return len(self._active_ids)

    def pending_count(self) -> int:
        with self._lock:
            return sum(1 for task in self._tasks.values() if task.status == DownloadStatus.QUEUED)

    # -- cancellation ------------------------------------------------------
    def cancel(self, task_id: str) -> bool:
        """Request cancellation; returns False when the task is unknown."""
        task = self.get(task_id)
        if task is None:
            return False
        if task.is_finished:
            return False

        task.cancel()
        if task.status == DownloadStatus.QUEUED:
            from downloads.services import download_service

            download_service.mark_cancelled(task)
        logger.info("Cancellation requested for task %s", task_id)
        return True

    def shutdown(self) -> None:
        """Stop worker threads (used by tests and graceful shutdown)."""
        self._shutdown.set()
        with self._lock:
            active_tasks = [self._tasks[task_id] for task_id in self._active_ids if task_id in self._tasks]
        for task in active_tasks:
            task.cancel()
        for _ in self._workers:
            self._queue.put(None)
        for worker in self._workers:
            worker.join()
        self._video_executor.shutdown(wait=True, cancel_futures=True)
        self._workers.clear()

    # -- recovery ----------------------------------------------------------
    def recover_interrupted(self) -> int:
        """Fail records left in flight by a previous process.

        The pending queue and worker threads are in-memory only, so after a
        Django restart any task still queued/running can never progress again.
        Marking it failed keeps the queue and history truthful (and lets the
        user retry it) instead of showing a download that is stuck forever.

        Uses its own short-lived connection handling so it is safe to call from
        process startup, outside any request.
        """
        close_old_connections()
        try:
            count = Download.objects.filter(status__in=_IN_FLIGHT_STATUSES).update(
                status=DownloadStatus.FAILED,
                error_message=INTERRUPTED_MESSAGE,
                completed_at=timezone.now(),
            )
        finally:
            close_old_connections()
        if count:
            logger.info("Recovered %s interrupted download(s) after restart", count)
        return count


_manager: Optional[DownloadManager] = None
_manager_lock = threading.Lock()


def get_manager() -> DownloadManager:
    """Return the process-wide download manager singleton.

    The first call also recovers tasks that a previous process left running,
    which is what makes an abrupt Django restart (or a code reload during
    ``runserver``) safe.
    """
    global _manager
    if _manager is None:
        with _manager_lock:
            if _manager is None:
                manager = DownloadManager()
                try:
                    manager.recover_interrupted()
                except Exception:  # pragma: no cover - e.g. table not migrated yet
                    logger.warning("Could not recover interrupted downloads", exc_info=True)
                _manager = manager
    return _manager
