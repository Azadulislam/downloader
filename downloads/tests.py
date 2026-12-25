"""Tests for path safety, progress helpers, the download manager and views."""

from __future__ import annotations

import json
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import yt_dlp
from django.http import JsonResponse
from django.test import TestCase, override_settings
from django.urls import reverse

from downloads.models import Download, DownloadKind, DownloadStatus
from downloads.services import download_manager as manager_module
from downloads.services import download_service
from downloads.services import paths as path_service
from downloads.services import progress_service
from downloads.services.download_manager import (
    DownloadManager,
    DownloadTask,
    DuplicateDownloadError,
)

VIDEO_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def fake_execute(task: DownloadTask) -> None:
    """Stand-in for the real yt-dlp execution (no network, no DB)."""
    task.update(status=DownloadStatus.COMPLETED, percentage=100.0, completed_videos=1)


def wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class TempRootMixin:
    """Point the allowed download roots at a throwaway directory."""

    def setUp(self) -> None:
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self._override = override_settings(
            DOWNLOAD_ROOT=self.root,
            ALLOWED_DOWNLOAD_ROOTS=[self.root],
        )
        self._override.enable()

    def tearDown(self) -> None:
        self._override.disable()
        self._tmp.cleanup()
        super().tearDown()


class PathSafetyTests(TempRootMixin, TestCase):
    def test_subdirectory_is_created_and_allowed(self):
        target = self.root / "shows" / "season1"
        resolved = path_service.validate_output_directory(str(target))
        self.assertEqual(resolved, target)
        self.assertTrue(target.is_dir())

    def test_directory_outside_root_is_rejected(self):
        with self.assertRaises(path_service.InvalidPathError):
            path_service.validate_output_directory(str(self.root.parent))

    def test_parent_traversal_is_rejected(self):
        sneaky = str(self.root / ".." / ".." / "escape")
        with self.assertRaises(path_service.InvalidPathError):
            path_service.validate_output_directory(sneaky)

    def test_existing_file_is_not_a_directory(self):
        file_path = self.root / "video.mp4"
        file_path.write_text("data")
        with self.assertRaises(path_service.InvalidPathError):
            path_service.validate_output_directory(str(file_path))

    def test_validate_existing_file_outside_root_is_rejected(self):
        outside = Path(self._tmp.name).parent / "outside.txt"
        with self.assertRaises(path_service.InvalidPathError):
            path_service.validate_existing_file(str(outside))

    def test_list_subdirectories_marks_current(self):
        (self.root / "movies").mkdir()
        entries = path_service.list_subdirectories(str(self.root))
        names = [entry["name"] for entry in entries]
        self.assertIn("movies", names)
        self.assertTrue(entries[0]["current"])


class ProgressServiceTests(TestCase):
    def test_percentage_requires_a_known_total(self):
        self.assertIsNone(progress_service.compute_percentage(500, None))
        self.assertIsNone(progress_service.compute_percentage(None, 100))

    def test_percentage_is_capped_below_100_while_running(self):
        self.assertEqual(progress_service.compute_percentage(50, 100), 50.0)
        self.assertEqual(progress_service.compute_percentage(100, 100), 99.9)

    def test_human_speed(self):
        self.assertEqual(progress_service.human_speed(1024 * 1024), "1.0 MB/s")
        self.assertIsNone(progress_service.human_speed(0))

    def test_human_eta(self):
        self.assertEqual(progress_service.human_eta(59), "59s")
        self.assertEqual(progress_service.human_eta(125), "2m 05s")
        self.assertEqual(progress_service.human_eta(3661), "1h 01m 01s")

    def test_snapshot_from_hook(self):
        snapshot = progress_service.snapshot_from_hook(
            {"status": "downloading", "downloaded_bytes": 50, "total_bytes": 100, "speed": 2048, "eta": 10}
        )
        self.assertEqual(snapshot["percentage"], 50.0)
        self.assertEqual(snapshot["speed"], "2.0 KB/s")
        self.assertEqual(snapshot["eta"], "10s")


class DownloadModelTests(TestCase):
    def test_failed_items_roundtrip(self):
        record = Download.objects.create(task_id="abc", url=VIDEO_URL)
        record.set_failed_items([{"url": VIDEO_URL, "title": "X", "error": "boom"}])
        record.save()
        record.refresh_from_db()
        self.assertEqual(record.get_failed_items()[0]["title"], "X")

    def test_is_finished(self):
        record = Download(task_id="t", url=VIDEO_URL, status=DownloadStatus.QUEUED)
        self.assertFalse(record.is_finished)
        record.status = DownloadStatus.COMPLETED
        self.assertTrue(record.is_finished)


class FriendlyErrorTests(TestCase):
    def test_missing_ffmpeg_is_explained(self):
        message = download_service._friendly_error(
            Exception("ERROR: ffmpeg is not installed. Merging is not possible")
        )
        self.assertIn("FFmpeg", message)

    def test_private_and_unavailable_videos_are_explained(self):
        self.assertEqual(
            download_service._friendly_error(Exception("Private video")), "This video is private."
        )
        self.assertEqual(
            download_service._friendly_error(Exception("Video unavailable")),
            "This video is unavailable.",
        )

    def test_unavailable_format_is_explained(self):
        message = download_service._friendly_error(
            Exception(
                "ERROR: [youtube] dQw4w9WgXcQ: Requested format is not available. "
                "Use --list-formats for a list of available formats"
            )
        )
        self.assertIn("not available", message)
        self.assertIn("another quality preset", message)

    def test_generic_error_has_the_prefix_removed(self):
        self.assertEqual(
            download_service._friendly_error(Exception("ERROR: something broke")),
            "something broke",
        )


class FormatOptionTests(TestCase):
    """Format selection plumbing between the view payload and yt-dlp."""

    def test_format_options_capture_audio_format(self):
        options = download_service._build_format_options(
            {
                "format_mode": "format",
                "format_id": "137",
                "has_audio": False,
                "audio_format_id": "140",
            }
        )
        self.assertEqual(options["format_id"], "137")
        self.assertFalse(options["has_audio"])
        self.assertEqual(options["audio_format_id"], "140")

    def test_format_options_reject_selector_injection(self):
        with self.assertRaises(download_service.TaskRequestError):
            download_service._build_format_options(
                {"format_mode": "format", "format_id": "137+140", "has_audio": False}
            )

    def test_selector_for_video_only_uses_best_audio(self):
        self.assertEqual(
            download_service._selector_for_format_id("137", False, VIDEO_URL), "137+bestaudio"
        )

    def test_selector_for_video_only_uses_chosen_audio(self):
        self.assertEqual(
            download_service._selector_for_format_id("137", False, VIDEO_URL, "140"), "137+140"
        )

    def test_selector_for_muxed_format_needs_no_merge(self):
        self.assertEqual(download_service._selector_for_format_id("18", True, VIDEO_URL), "18")

    def test_selector_for_video_only_without_audio_id_never_falls_back_to_video(self):
        # Must merge audio rather than returning the bare video id.
        selector = download_service._selector_for_format_id("137", False, VIDEO_URL)
        self.assertIn("+", selector)


class PlaylistConcurrencyRequestTests(TempRootMixin, TestCase):
    PLAYLIST_URL = "https://www.youtube.com/playlist?list=PLtest123"

    def test_default_and_supported_concurrency_values(self):
        for value in (None, "1", "2", "3"):
            payload = {
                "kind": "playlist",
                "url": self.PLAYLIST_URL,
                "output_dir": str(self.root),
                "format_mode": "preset",
                "preset": "best",
            }
            if value is not None:
                payload["concurrency"] = value
            task = download_service.build_task(payload)
            self.assertEqual(task.concurrency, int(value) if value is not None else 2)

    def test_concurrency_above_three_is_rejected(self):
        with self.assertRaises(download_service.TaskRequestError):
            download_service.build_task(
                {
                    "kind": "playlist",
                    "url": self.PLAYLIST_URL,
                    "output_dir": str(self.root),
                    "format_mode": "preset",
                    "preset": "best",
                    "concurrency": "4",
                }
            )


class PlaylistProgressHookTests(TestCase):
    """A playlist must expose progress of the individual video in flight."""

    def _playlist_task(self) -> DownloadTask:
        task = DownloadTask(kind=DownloadKind.PLAYLIST, url=VIDEO_URL, total_videos=2)
        task.add_item(1, url=VIDEO_URL, title="First")
        task.add_item(2, url=VIDEO_URL, title="Second")
        return task

    def test_hook_tracks_current_item_percentage(self):
        task = self._playlist_task()
        hook = download_service._make_progress_hook(task, 1)

        hook({"status": "downloading", "downloaded_bytes": 50, "total_bytes": 100})
        self.assertEqual(task.items[0]["percentage"], 50.0)
        self.assertEqual(task.items[1]["percentage"], 0.0)
        # Overall progress reflects the single video's share of the playlist.
        self.assertEqual(task.percentage, 25.0)

        hook({"status": "finished", "downloaded_bytes": 100, "total_bytes": 100})
        self.assertEqual(task.items[0]["percentage"], 100.0)

    def test_hook_without_item_index_leaves_items_untouched(self):
        task = self._playlist_task()
        download_service._make_progress_hook(task)(
            {"status": "downloading", "downloaded_bytes": 50, "total_bytes": 100}
        )
        self.assertEqual(task.items[0]["percentage"], 0.0)

    def test_concurrent_hooks_keep_each_videos_progress_independent(self):
        task = self._playlist_task()
        first = download_service._make_progress_hook(task, 1)
        second = download_service._make_progress_hook(task, 2)
        barrier = threading.Barrier(2)

        def update(hook, data):
            barrier.wait(timeout=2)
            for _ in range(20):
                hook(data)

        with ThreadPoolExecutor(max_workers=2) as executor:
            left = executor.submit(
                update,
                first,
                {
                    "status": "downloading",
                    "downloaded_bytes": 25,
                    "total_bytes": 100,
                    "speed": 1024,
                    "eta": 10,
                },
            )
            right = executor.submit(
                update,
                second,
                {
                    "status": "downloading",
                    "downloaded_bytes": 75,
                    "total_bytes": 100,
                    "speed": 2048,
                    "eta": 5,
                },
            )
            left.result(timeout=3)
            right.result(timeout=3)

        self.assertEqual(task.items[0]["percentage"], 25.0)
        self.assertEqual(task.items[0]["speed"], "1.0 KB/s")
        self.assertEqual(task.items[0]["eta"], "10s")
        self.assertEqual(task.items[1]["percentage"], 75.0)
        self.assertEqual(task.items[1]["speed"], "2.0 KB/s")
        self.assertEqual(task.items[1]["eta"], "5s")
        self.assertEqual(task.percentage, 50.0)

    def test_hook_aborts_when_task_is_cancelled(self):
        task = self._playlist_task()
        task.cancel()
        with self.assertRaises(yt_dlp.utils.DownloadCancelled):
            download_service._make_progress_hook(task, 1)({"status": "downloading"})


class DownloadCancellationMappingTests(TempRootMixin, TestCase):
    """A cancel racing a download/merge error must surface as cancelled."""

    def _download_error(self) -> yt_dlp.utils.DownloadError:
        # Raised by yt-dlp when the media download or the FFmpeg merge fails.
        return yt_dlp.utils.DownloadError("ERROR: You have requested merging of multiple formats but ffmpeg is not installed")

    def test_error_is_reported_as_cancelled_when_task_is_cancelled(self):
        task = DownloadTask(kind=DownloadKind.VIDEO, url=VIDEO_URL)
        task.cancel()
        with mock.patch("yt_dlp.YoutubeDL") as ydl_cls:
            ydl_cls.return_value.__enter__.return_value.extract_info.side_effect = self._download_error()
            with self.assertRaises(download_service.TaskCancelled):
                download_service._download_one(task, VIDEO_URL, self.root, "18")

    def test_error_is_reported_as_failure_when_not_cancelled(self):
        task = DownloadTask(kind=DownloadKind.VIDEO, url=VIDEO_URL)
        with mock.patch("yt_dlp.YoutubeDL") as ydl_cls:
            ydl_cls.return_value.__enter__.return_value.extract_info.side_effect = self._download_error()
            with self.assertRaises(download_service.TaskFailed):
                download_service._download_one(task, VIDEO_URL, self.root, "18")


class DownloadManagerTests(TempRootMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        self._previous = manager_module._manager
        manager_module._manager = DownloadManager(max_workers=1)
        self.manager = manager_module._manager

    def tearDown(self) -> None:
        self.manager.shutdown()
        manager_module._manager = self._previous
        super().tearDown()

    def _task(self, url: str = VIDEO_URL) -> DownloadTask:
        return DownloadTask(kind=DownloadKind.VIDEO, url=url, title="Example")

    def test_submit_runs_task_to_completion(self):
        with mock.patch(
            "downloads.services.download_service.execute_task", side_effect=fake_execute
        ):
            task = self._task()
            self.manager.submit(task)
            self.assertTrue(wait_for(lambda: task.is_finished))
        self.assertEqual(task.status, DownloadStatus.COMPLETED)
        self.assertEqual(self.manager.active_count(), 0)

    def test_worker_marks_task_failed_when_execute_raises(self):
        def boom(_task):
            raise RuntimeError("kaboom")

        def fake_mark_failed(task, message):
            task.update(status=DownloadStatus.FAILED, error=message)

        with mock.patch(
            "downloads.services.download_service.execute_task", side_effect=boom
        ), mock.patch(
            "downloads.services.download_service.mark_failed", side_effect=fake_mark_failed
        ):
            task = self._task()
            self.manager.submit(task)
            self.assertTrue(wait_for(lambda: task.is_finished))
        self.assertEqual(task.status, DownloadStatus.FAILED)
        self.assertIn("kaboom", task.error)
        # The failed task must be released from the active set.
        self.assertEqual(self.manager.active_count(), 0)

    def test_duplicate_active_url_is_rejected(self):
        release = threading.Event()

        def blocking_execute(task: DownloadTask) -> None:
            release.wait(timeout=5)
            task.update(status=DownloadStatus.COMPLETED)

        with mock.patch(
            "downloads.services.download_service.execute_task", side_effect=blocking_execute
        ):
            first = self._task()
            self.manager.submit(first)
            # Wait until the worker has picked the task up so it is not marked
            # finished by the duplicate check.
            wait_for(lambda: self.manager.active_count() == 1)
            with self.assertRaises(DuplicateDownloadError):
                self.manager.submit(self._task())
            release.set()
            wait_for(lambda: first.is_finished)

    def test_cancel_marks_queued_task_cancelled(self):
        release = threading.Event()

        def blocking_execute(task: DownloadTask) -> None:
            release.wait(timeout=5)

        with mock.patch(
            "downloads.services.download_service.execute_task", side_effect=blocking_execute
        ):
            task = self._task()
            self.manager.submit(task)
            wait_for(lambda: self.manager.active_count() == 1)
            queued = self._task(url="https://www.youtube.com/watch?v=aaaaaaaaaaa")
            self.manager.submit(queued)
            self.assertTrue(self.manager.cancel(queued.task_id))
            self.assertTrue(queued.is_cancelled)
            self.assertEqual(queued.status, DownloadStatus.CANCELLED)
            release.set()
            wait_for(lambda: task.is_finished)

    def test_cancel_unknown_task_returns_false(self):
        self.assertFalse(self.manager.cancel("does-not-exist"))

    def test_list_tasks_and_pending_count(self):
        with mock.patch(
            "downloads.services.download_service.execute_task", side_effect=fake_execute
        ):
            task = self._task()
            self.manager.submit(task)
            wait_for(lambda: task.is_finished)
        snapshots = self.manager.list_tasks()
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0]["task_id"], task.task_id)
        self.assertIn("percentage", snapshots[0])


class RecoveryTests(TestCase):
    """Tasks left in flight by a previous process must not stay stuck."""

    def _manager(self) -> DownloadManager:
        manager = DownloadManager(max_workers=1)
        self.addCleanup(manager.shutdown)
        return manager

    def test_recover_marks_stale_tasks_failed(self):
        stale = [
            Download.objects.create(
                task_id=f"stale-{status.value}",
                kind=DownloadKind.VIDEO,
                url=VIDEO_URL,
                status=status,
            )
            for status in (
                DownloadStatus.QUEUED,
                DownloadStatus.DOWNLOADING,
                DownloadStatus.PROCESSING,
            )
        ]
        done = Download.objects.create(
            task_id="already-done",
            kind=DownloadKind.VIDEO,
            url=VIDEO_URL,
            status=DownloadStatus.COMPLETED,
        )

        recovered = self._manager().recover_interrupted()

        self.assertEqual(recovered, len(stale))
        for record in stale:
            record.refresh_from_db()
            self.assertEqual(record.status, DownloadStatus.FAILED)
            self.assertTrue(record.error_message)
            self.assertIsNotNone(record.completed_at)
        done.refresh_from_db()
        self.assertEqual(done.status, DownloadStatus.COMPLETED)

    def test_recover_is_a_noop_without_stale_tasks(self):
        self.assertEqual(self._manager().recover_interrupted(), 0)


class DownloadViewTests(TempRootMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        self._previous = manager_module._manager
        manager_module._manager = DownloadManager(max_workers=1)
        self.manager = manager_module._manager
        self._patch = mock.patch(
            "downloads.services.download_service.execute_task", side_effect=fake_execute
        )
        self._patch.start()

    def tearDown(self) -> None:
        self._patch.stop()
        self.manager.shutdown()
        manager_module._manager = self._previous
        super().tearDown()

    def _post(self, url: str, payload: dict):
        return self.client.post(url, data=json.dumps(payload), content_type="application/json")

    def test_start_video_download_creates_record(self):
        response = self._post(
            reverse("downloads:start"),
            {
                "kind": "video",
                "url": VIDEO_URL,
                "output_dir": str(self.root),
                "format_mode": "preset",
                "preset": "best",
                "title": "Example",
            },
        )
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertTrue(Download.objects.filter(task_id=body["task"]["task_id"]).exists())

    def test_start_rejects_invalid_url(self):
        response = self._post(reverse("downloads:start"), {"kind": "video", "url": "not-a-url"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["ok"])

    def test_duplicate_start_leaves_no_orphan_record(self):
        release = threading.Event()

        def blocking_execute(task: DownloadTask) -> None:
            release.wait(timeout=5)
            task.update(status=DownloadStatus.COMPLETED)

        payload = {
            "kind": "video",
            "url": VIDEO_URL,
            "output_dir": str(self.root),
            "format_mode": "preset",
            "preset": "best",
        }
        with mock.patch(
            "downloads.services.download_service.execute_task", side_effect=blocking_execute
        ):
            first = self._post(reverse("downloads:start"), payload)
            self.assertEqual(first.status_code, 201)
            wait_for(lambda: self.manager.active_count() == 1)

            before = Download.objects.count()
            second = self._post(reverse("downloads:start"), payload)
            self.assertEqual(second.status_code, 409)
            # The rejected request must not leave a stray queued record behind.
            self.assertEqual(Download.objects.count(), before)

            release.set()
            wait_for(lambda: self.manager.active_count() == 0)

    def test_start_rejects_playlist_url_for_video_kind(self):
        response = self._post(
            reverse("downloads:start"),
            {"kind": "video", "url": "https://www.youtube.com/playlist?list=PLabc123"},
        )
        self.assertEqual(response.status_code, 400)

    def test_task_status_unknown_returns_404(self):
        response = self.client.get(reverse("downloads:status", args=["missing"]))
        self.assertEqual(response.status_code, 404)

    def test_cancel_unknown_returns_409(self):
        response = self.client.post(reverse("downloads:cancel", args=["missing"]))
        self.assertEqual(response.status_code, 409)

    def test_queue_endpoint(self):
        response = self.client.get(reverse("downloads:queue_list"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])

    def test_queue_lists_failed_records_after_manager_restart(self):
        record = Download.objects.create(
            task_id="failed-playlist",
            kind=DownloadKind.PLAYLIST,
            url="https://www.youtube.com/playlist?list=PLtest123",
            status=DownloadStatus.FAILED,
            total_videos=2,
            concurrency=3,
        )
        record.set_failed_items(
            [
                {
                    "index": "2",
                    "url": "https://www.youtube.com/watch?v=bbbbbbbbbbb",
                    "title": "Failed video",
                    "thumbnail": "https://example.test/thumb.jpg",
                    "error": "Network interrupted",
                }
            ]
        )
        record.save()

        task = next(
            item
            for item in self.client.get(reverse("downloads:queue_list")).json()["tasks"]
            if item["task_id"] == record.task_id
        )

        self.assertEqual(task["concurrency"], 3)
        self.assertEqual(task["items"][0]["status"], DownloadStatus.FAILED)
        self.assertEqual(task["items"][0]["thumbnail"], "https://example.test/thumb.jpg")

    def test_queue_retry_creates_a_linked_task_for_one_failed_video(self):
        record = Download.objects.create(
            task_id="playlist-retry-source",
            kind=DownloadKind.PLAYLIST,
            url="https://www.youtube.com/playlist?list=PLtest123",
            playlist_title="Retry playlist",
            output_directory=str(self.root),
            format_selector="best",
            quality="Best",
            status=DownloadStatus.FAILED,
            concurrency=2,
        )
        record.set_failed_items(
            [
                {
                    "index": "2",
                    "url": "https://www.youtube.com/watch?v=bbbbbbbbbbb",
                    "title": "Failed video",
                    "error": "Network interrupted",
                }
            ]
        )
        record.save()

        response = self._post(
            reverse("downloads:retry_playlist_item", args=[record.task_id, 2]),
            {},
        )

        self.assertEqual(response.status_code, 201)
        retry = Download.objects.get(task_id=response.json()["task"]["task_id"])
        self.assertEqual(retry.retry_of_id, record.pk)
        self.assertEqual(retry.kind, DownloadKind.PLAYLIST)
        self.assertEqual(retry.concurrency, 2)
        self.assertEqual(Download.objects.count(), 2)

    def test_queue_retry_selected_enqueues_multiple_failed_items_and_tasks(self):
        playlist = Download.objects.create(
            task_id="playlist-retry-multiple",
            kind=DownloadKind.PLAYLIST,
            url="https://www.youtube.com/playlist?list=PLtest123",
            playlist_title="Retry playlist",
            output_directory=str(self.root),
            format_selector="best",
            quality="Best",
            status=DownloadStatus.FAILED,
            concurrency=2,
        )
        playlist.set_failed_items(
            [
                {"index": 1, "url": VIDEO_URL, "title": "First failed", "error": "Network"},
                {
                    "index": 3,
                    "url": "https://www.youtube.com/watch?v=bbbbbbbbbbb",
                    "title": "Second failed",
                    "error": "Unavailable",
                },
            ]
        )
        playlist.save()
        video = Download.objects.create(
            task_id="video-retry-multiple",
            kind=DownloadKind.VIDEO,
            url="https://www.youtube.com/watch?v=M7lc1UVf-VE",
            output_directory=str(self.root),
            format_selector="best",
            quality="Best",
            status=DownloadStatus.FAILED,
        )

        queued_tasks = []
        with mock.patch.object(
            DownloadManager,
            "submit",
            autospec=True,
            side_effect=lambda manager, task: queued_tasks.append(task),
        ):
            response = self._post(
                reverse("downloads:retry_selected"),
                {
                    "tasks": [
                        {"task_id": playlist.task_id, "item_indices": [3, 1]},
                        {"task_id": video.task_id},
                    ]
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["queued_count"], 2)
        retries = list(Download.objects.filter(retry_of__in=[playlist, video]).order_by("retry_of_id"))
        self.assertEqual(len(retries), 2)
        playlist_retry = next(record for record in retries if record.retry_of_id == playlist.pk)
        self.assertEqual(playlist_retry.total_videos, 2)
        playlist_task = next(task for task in queued_tasks if task.retry_of_id == playlist.pk)
        self.assertEqual(
            [video["title"] for video in playlist_task.options["videos"]],
            ["Second failed", "First failed"],
        )
        retry_task = next(
            item
            for item in response.json()["results"]
            if item["task_id"] == playlist.task_id
        )
        persisted_playlist_retry = Download.objects.get(task_id=retry_task["retry_task_id"])
        self.assertEqual(persisted_playlist_retry.total_videos, 2)

    def test_queue_retry_selected_rejects_non_failed_playlist_item(self):
        record = Download.objects.create(
            task_id="playlist-retry-stale-selection",
            kind=DownloadKind.PLAYLIST,
            url="https://www.youtube.com/playlist?list=PLtest123",
            status=DownloadStatus.FAILED,
            output_directory=str(self.root),
            format_selector="best",
        )
        record.set_failed_items(
            [{"index": 1, "url": VIDEO_URL, "title": "Failed video", "error": "Network"}]
        )
        record.save()

        response = self._post(
            reverse("downloads:retry_selected"),
            {"tasks": [{"task_id": record.task_id, "item_indices": [2]}]},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["queued_count"], 0)
        self.assertIn("not marked as failed", response.json()["results"][0]["error"])
        self.assertEqual(Download.objects.count(), 1)

    def test_queue_retry_rejects_duplicate_active_playlist_retries(self):
        record = Download.objects.create(
            task_id="playlist-retry-source-duplicate",
            kind=DownloadKind.PLAYLIST,
            url="https://www.youtube.com/playlist?list=PLtest123",
            playlist_title="Retry playlist",
            output_directory=str(self.root),
            format_selector="best",
            status=DownloadStatus.FAILED,
        )
        record.set_failed_items(
            [
                {
                    "index": "1",
                    "url": "https://www.youtube.com/watch?v=bbbbbbbbbbb",
                    "title": "Failed video",
                    "error": "Network interrupted",
                }
            ]
        )
        record.save()
        release = threading.Event()

        def blocking_execute(task):
            release.wait(timeout=5)
            task.update(status=DownloadStatus.COMPLETED)

        with mock.patch(
            "downloads.services.download_service.execute_task",
            side_effect=blocking_execute,
        ):
            first = self._post(
                reverse("downloads:retry_playlist_item", args=[record.task_id, 1]),
                {},
            )
            self.assertEqual(first.status_code, 201)
            self.assertTrue(wait_for(lambda: self.manager.active_count() == 1))
            second = self._post(
                reverse("downloads:retry_playlist_item", args=[record.task_id, 1]),
                {},
            )
            self.assertEqual(second.status_code, 409)
            release.set()

        self.assertEqual(Download.objects.count(), 2)

    def test_output_dirs_endpoint(self):
        (self.root / "clips").mkdir()
        response = self.client.get(reverse("downloads:output_dirs"))
        names = [entry["name"] for entry in response.json()["entries"]]
        self.assertIn("clips", names)

    def test_task_status_returns_persisted_record(self):
        record = Download.objects.create(
            task_id="persisted1", url=VIDEO_URL, status=DownloadStatus.COMPLETED
        )
        response = self.client.get(reverse("downloads:status", args=[record.task_id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["task"]["status"], DownloadStatus.COMPLETED)

    def test_status_payload_exposes_required_progress_fields(self):
        task = DownloadTask(kind=DownloadKind.VIDEO, url=VIDEO_URL, title="Example")
        self.manager.submit(task)
        self.assertTrue(wait_for(lambda: task.is_finished))

        payload = self.client.get(reverse("downloads:status", args=[task.task_id])).json()["task"]
        for field in (
            "task_id",
            "title",
            "status",
            "percentage",
            "speed",
            "eta",
            "current_video",
            "completed_videos",
            "total_videos",
            "error",
        ):
            self.assertIn(field, payload)
        self.assertEqual(payload["task_id"], task.task_id)


class PageRenderTests(TempRootMixin, TestCase):
    def test_all_pages_render(self):
        for name in ["core:home", "downloader:video", "downloader:playlist", "downloads:queue", "history:list", "core:settings"]:
            with self.subTest(page=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 200)


class PlaylistFolderNameTests(TempRootMixin, TestCase):
    """Sanitising playlist titles into safe, Windows-compatible folder names."""

    def test_invalid_windows_characters_are_replaced(self):
        name = path_service.sanitize_folder_name('Rock: Best / of <2024>? "Hits"|*')
        for char in '<>:"/\\|?*':
            self.assertNotIn(char, name)

    def test_blank_title_falls_back(self):
        self.assertEqual(path_service.sanitize_folder_name("   "), "Playlist")
        self.assertEqual(path_service.sanitize_folder_name("", fallback="X"), "X")

    def test_only_dots_falls_back(self):
        self.assertEqual(path_service.sanitize_folder_name("..."), "Playlist")

    def test_long_title_is_truncated(self):
        name = path_service.sanitize_folder_name("a" * 500)
        self.assertLessEqual(len(name), 120)

    def test_trailing_dots_and_spaces_are_removed(self):
        self.assertEqual(path_service.sanitize_folder_name("Name... "), "Name")

    def test_reserved_device_name_is_prefixed(self):
        self.assertTrue(path_service.sanitize_folder_name("CON").startswith("_"))
        self.assertTrue(path_service.sanitize_folder_name("com1").startswith("_"))

    def test_path_separators_never_survive(self):
        name = path_service.sanitize_folder_name("..\\..\\Windows\\System32")
        self.assertNotIn("/", name)
        self.assertNotIn("\\", name)
        # The result is a single path component, never "." or "..".
        self.assertEqual(Path(name).name, name)
        self.assertNotIn(name, {".", ".."})


class CreatePlaylistDirectoryTests(TempRootMixin, TestCase):
    def test_creates_folder_named_after_title(self):
        folder = path_service.create_playlist_directory(self.root, "Python Tutorial")
        self.assertEqual(folder.name, "Python Tutorial")
        self.assertTrue(folder.is_dir())
        self.assertTrue(path_service.is_within(folder, self.root))

    def test_duplicate_titles_get_unique_suffixes(self):
        first = path_service.create_playlist_directory(self.root, "Python Tutorial")
        second = path_service.create_playlist_directory(self.root, "Python Tutorial")
        third = path_service.create_playlist_directory(self.root, "Python Tutorial")
        self.assertEqual(first.name, "Python Tutorial")
        self.assertEqual(second.name, "Python Tutorial (2)")
        self.assertEqual(third.name, "Python Tutorial (3)")

    def test_does_not_touch_existing_files(self):
        first = path_service.create_playlist_directory(self.root, "Mix")
        marker = first / "existing.mp4"
        marker.write_text("keep me")
        second = path_service.create_playlist_directory(self.root, "Mix")
        self.assertEqual(second.name, "Mix (2)")
        self.assertTrue(marker.exists())

    def test_traversal_title_stays_inside_base(self):
        folder = path_service.create_playlist_directory(self.root, "../../escape")
        self.assertTrue(path_service.is_within(folder, self.root))
        self.assertEqual(folder.parent, self.root)


class PlaylistExecutionTests(TempRootMixin, TestCase):
    """Playlist downloads must land in their own folder."""

    PLAYLIST_URL = "https://www.youtube.com/playlist?list=PLtest123"

    def setUp(self) -> None:
        super().setUp()
        self._previous_manager = manager_module._manager
        manager_module._manager = DownloadManager(max_workers=2)
        self.manager = manager_module._manager

    def tearDown(self) -> None:
        self.manager.shutdown()
        manager_module._manager = self._previous_manager
        super().tearDown()

    def _fake_download(self, task, url, output_dir, selector, *, item_index=None):
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / f"video_{item_index}.mp4"
        path.write_text("data")
        return f"Video {item_index}", path

    def _enumerated(self) -> dict:
        return {
            "type": "playlist",
            "title": "My Favourite Music",
            "entries": [
                {"url": "https://www.youtube.com/watch?v=aaaa", "id": "aaaa", "title": "One", "available": True},
                {"url": "https://www.youtube.com/watch?v=bbbb", "id": "bbbb", "title": "Two", "available": True},
            ],
        }

    def _build(self, **extra) -> DownloadTask:
        payload = {
            "kind": "playlist",
            "url": self.PLAYLIST_URL,
            "output_dir": str(self.root),
            "format_mode": "preset",
            "preset": "best",
            "playlist_title": "My Favourite Music",
        }
        payload.update(extra)
        return download_service.build_task(payload)

    def test_downloads_into_own_folder_and_never_the_base_dir(self):
        task = self._build()
        with mock.patch.object(
            download_service, "_download_one", side_effect=self._fake_download
        ), mock.patch(
            "downloader.services.playlist_service.extract_playlist",
            return_value=self._enumerated(),
        ):
            download_service.execute_task(task)

        record = Download.objects.get(task_id=task.task_id)
        folder = Path(record.output_directory)
        self.assertEqual(record.status, DownloadStatus.COMPLETED)
        self.assertEqual(folder.name, "My Favourite Music")
        self.assertTrue(path_service.is_within(folder, self.root))
        self.assertEqual(sorted(p.name for p in folder.glob("*.mp4")), ["video_1.mp4", "video_2.mp4"])
        # Nothing was written directly into the base download directory.
        self.assertEqual(list(self.root.glob("*.mp4")), [])
        self.assertEqual(record.output_path, str(folder))

    def test_same_playlist_again_creates_numbered_folder(self):
        with mock.patch.object(
            download_service, "_download_one", side_effect=self._fake_download
        ), mock.patch(
            "downloader.services.playlist_service.extract_playlist",
            return_value=self._enumerated(),
        ):
            first = self._build()
            download_service.execute_task(first)
            second = self._build()
            download_service.execute_task(second)

        first_dir = Path(Download.objects.get(task_id=first.task_id).output_directory)
        second_dir = Path(Download.objects.get(task_id=second.task_id).output_directory)
        self.assertEqual(first_dir.name, "My Favourite Music")
        self.assertEqual(second_dir.name, "My Favourite Music (2)")
        self.assertTrue((first_dir / "video_1.mp4").exists())

    def test_selected_videos_use_the_playlist_folder(self):
        task = self._build(
            videos=[
                {
                    "url": "https://www.youtube.com/watch?v=aaaaaaaaaaa",
                    "id": "aaaaaaaaaaa",
                    "title": "One",
                }
            ]
        )
        with mock.patch.object(download_service, "_download_one", side_effect=self._fake_download):
            download_service.execute_task(task)
        record = Download.objects.get(task_id=task.task_id)
        folder = Path(record.output_directory)
        self.assertEqual(folder.name, "My Favourite Music")
        self.assertEqual(record.completed_videos, 1)

    def test_requested_limits_control_parallel_video_downloads(self):
        videos = [
            {
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "id": video_id,
                "title": f"Video {index}",
            }
            for index, video_id in enumerate(
                ("aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc", "ddddddddddd", "eeeeeeeeeee", "ffffffffffg"),
                start=1,
            )
        ]

        for limit in (1, 2, 3):
            active = 0
            peak = 0
            active_lock = threading.Lock()

            def concurrent_download(task, url, output_dir, selector, *, item_index=None):
                nonlocal active, peak
                with active_lock:
                    active += 1
                    peak = max(peak, active)
                try:
                    time.sleep(0.03)
                    output_dir.mkdir(parents=True, exist_ok=True)
                    return f"Video {item_index}", output_dir / f"video_{item_index}.mp4"
                finally:
                    with active_lock:
                        active -= 1

            task = self._build(concurrency=str(limit), videos=videos)
            with mock.patch.object(
                download_service, "_download_one", side_effect=concurrent_download
            ):
                download_service.execute_task(task)

            self.assertEqual(peak, limit)
            self.assertEqual(task.status, DownloadStatus.COMPLETED)

    def test_video_failure_does_not_stop_pending_playlist_items(self):
        videos = [
            {
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "id": video_id,
                "title": f"Video {index}",
            }
            for index, video_id in enumerate(
                ("aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc", "ddddddddddd"),
                start=1,
            )
        ]
        started = []

        def download_with_one_failure(task, url, output_dir, selector, *, item_index=None):
            started.append(item_index)
            if item_index == 1:
                raise download_service.TaskFailed("Network interrupted")
            return f"Video {item_index}", output_dir / f"video_{item_index}.mp4"

        task = self._build(concurrency="2", videos=videos)
        with mock.patch.object(
            download_service, "_download_one", side_effect=download_with_one_failure
        ):
            download_service.execute_task(task)

        self.assertCountEqual(started, [1, 2, 3, 4])
        self.assertEqual(task.status, DownloadStatus.COMPLETED)
        self.assertEqual(task.completed_videos, 3)
        self.assertEqual(
            [item["status"] for item in task.items],
            [
                DownloadStatus.FAILED,
                DownloadStatus.COMPLETED,
                DownloadStatus.COMPLETED,
                DownloadStatus.COMPLETED,
            ],
        )
        record = Download.objects.get(task_id=task.task_id)
        self.assertEqual(record.get_failed_items()[0]["index"], 1)

    def test_separate_playlists_share_the_global_three_video_limit(self):
        videos = [
            {
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "id": video_id,
                "title": f"Video {index}",
            }
            for index, video_id in enumerate(
                ("aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc", "ddddddddddd"),
                start=1,
            )
        ]
        active = 0
        peak = 0
        active_lock = threading.Lock()

        def concurrent_download(task, url, output_dir, selector, *, item_index=None):
            nonlocal active, peak
            with active_lock:
                active += 1
                peak = max(peak, active)
            try:
                time.sleep(0.03)
                output_dir.mkdir(parents=True, exist_ok=True)
                return f"Video {item_index}", output_dir / f"video_{item_index}.mp4"
            finally:
                with active_lock:
                    active -= 1

        first = self._build(concurrency="3", videos=videos)
        second = self._build(
            url="https://www.youtube.com/playlist?list=PLsecond123",
            playlist_title="Another playlist",
            concurrency="3",
            videos=videos,
        )
        with mock.patch.object(
            download_service, "_download_one", side_effect=concurrent_download
        ):
            self.manager.submit(first)
            self.manager.submit(second)
            self.assertTrue(wait_for(lambda: first.is_finished and second.is_finished))

        self.assertEqual(peak, 3)
        self.assertEqual(first.status, DownloadStatus.COMPLETED)
        self.assertEqual(second.status, DownloadStatus.COMPLETED)


    def test_reuse_flag_keeps_the_existing_folder(self):
        with mock.patch.object(
            download_service, "_download_one", side_effect=self._fake_download
        ), mock.patch(
            "downloader.services.playlist_service.extract_playlist",
            return_value=self._enumerated(),
        ):
            first = self._build()
            download_service.execute_task(first)

            existing = Path(Download.objects.get(task_id=first.task_id).output_directory)
            retry = self._build(output_dir=str(existing), reuse_folder=True)
            download_service.execute_task(retry)

        reused = Path(Download.objects.get(task_id=retry.task_id).output_directory)
        self.assertEqual(reused, existing)
        self.assertEqual(Download.objects.get(task_id=retry.task_id).status, DownloadStatus.COMPLETED)
        # No nested "My Favourite Music/My Favourite Music" folder was created.
        self.assertFalse((existing / "My Favourite Music").exists())


class OpenFolderViewTests(TempRootMixin, TestCase):
    def test_unknown_task_returns_404(self):
        response = self.client.post(reverse("downloads:open_folder", args=["missing"]))
        self.assertEqual(response.status_code, 404)

    def test_task_without_folder_returns_400(self):
        Download.objects.create(task_id="nofolder", url=VIDEO_URL)
        response = self.client.post(reverse("downloads:open_folder", args=["nofolder"]))
        self.assertEqual(response.status_code, 400)

    def test_valid_folder_calls_open_service(self):
        folder = self.root / "My Playlist"
        folder.mkdir()
        Download.objects.create(
            task_id="hasfolder",
            url=VIDEO_URL,
            kind=DownloadKind.PLAYLIST,
            output_directory=str(folder),
        )
        with mock.patch(
            "downloads.views.open_service.open_path", return_value=JsonResponse({"ok": True})
        ) as opener:
            response = self.client.post(reverse("downloads:open_folder", args=["hasfolder"]))
        self.assertEqual(response.status_code, 200)
        opener.assert_called_once()
        self.assertTrue(path_service.is_within(Path(opener.call_args.args[0]), self.root))


class AnalyzeSuggestedFolderTests(TestCase):
    def test_playlist_analyze_reports_the_destination_folder(self):
        data = {"type": "playlist", "title": "Rock: Best/Of?", "entries": []}
        with mock.patch(
            "downloader.views.playlist_service.extract_playlist", return_value=dict(data)
        ):
            response = self.client.post(
                reverse("downloader:analyze"),
                data=json.dumps({"url": "https://www.youtube.com/playlist?list=PLabc"}),
                content_type="application/json",
            )
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["suggested_folder"], "Rock_ Best_Of_")
        self.assertNotIn("/", body["suggested_folder"])
