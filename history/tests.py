"""Tests for the history page actions: retry, delete and open."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse

from downloads.models import Download, DownloadKind, DownloadStatus
from downloads.services import download_manager as manager_module
from downloads.services.download_manager import DownloadManager

VIDEO_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def fake_execute(task) -> None:
    task.update(status=DownloadStatus.COMPLETED, percentage=100.0, completed_videos=1)


class HistoryViewTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self._override = override_settings(
            DOWNLOAD_ROOT=self.root,
            ALLOWED_DOWNLOAD_ROOTS=[self.root],
        )
        self._override.enable()

        self._previous = manager_module._manager
        manager_module._manager = DownloadManager(max_workers=1)
        self._patch = mock.patch(
            "downloads.services.download_service.execute_task", side_effect=fake_execute
        )
        self._patch.start()

    def tearDown(self) -> None:
        self._patch.stop()
        manager_module._manager.shutdown()
        manager_module._manager = self._previous
        self._override.disable()
        self._tmp.cleanup()
        super().tearDown()

    def _record(self, **kwargs) -> Download:
        defaults = {
            "task_id": "task-1",
            "kind": DownloadKind.VIDEO,
            "url": VIDEO_URL,
            "title": "Example",
            "output_directory": str(self.root),
            "format_selector": "bestvideo+bestaudio/best",
            "quality": "1080p",
            "status": DownloadStatus.FAILED,
        }
        defaults.update(kwargs)
        return Download.objects.create(**defaults)

    def _post(self, name: str, pk: int, payload: dict | None = None):
        return self.client.post(
            reverse(name, args=[pk]),
            data=json.dumps(payload or {}),
            content_type="application/json",
        )

    def test_history_page_renders(self):
        response = self.client.get(reverse("history:list"))
        self.assertEqual(response.status_code, 200)

    def test_delete_keeps_file_by_default(self):
        file_path = self.root / "video.mp4"
        file_path.write_text("data")
        record = self._record(output_path=str(file_path), status=DownloadStatus.COMPLETED)

        response = self._post("history:delete", record.pk, {"delete_files": False})

        self.assertEqual(response.status_code, 200)
        self.assertTrue(file_path.exists())
        self.assertFalse(Download.objects.filter(pk=record.pk).exists())

    def test_delete_removes_file_when_confirmed(self):
        file_path = self.root / "video.mp4"
        file_path.write_text("data")
        record = self._record(output_path=str(file_path), status=DownloadStatus.COMPLETED)

        response = self._post("history:delete", record.pk, {"delete_files": True})

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["file_deleted"])
        self.assertFalse(file_path.exists())
        self.assertFalse(Download.objects.filter(pk=record.pk).exists())

    def test_retry_creates_a_new_task(self):
        record = self._record()
        response = self._post("history:retry", record.pk)
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.json()["ok"])
        self.assertEqual(Download.objects.count(), 2)
        retry = Download.objects.get(task_id=response.json()["task"]["task_id"])
        self.assertEqual(retry.retry_of_id, record.pk)

    def test_retry_conflict_leaves_no_orphan_record(self):
        """A rejected retry must not leave a persisted (queued) row behind."""
        record = self._record()
        with mock.patch.object(
            DownloadManager,
            "submit",
            side_effect=manager_module.DuplicateDownloadError("duplicate"),
        ):
            response = self._post("history:retry", record.pk)

        self.assertEqual(response.status_code, 409)
        self.assertFalse(response.json()["ok"])
        # Only the original record remains; the rejected task row was removed.
        self.assertEqual(Download.objects.count(), 1)

    def test_open_file_without_path_returns_error(self):
        record = self._record(output_path="")
        response = self._post("history:open_file", record.pk)
        self.assertEqual(response.status_code, 400)

    def test_open_directory_for_missing_folder_returns_error(self):
        record = self._record(output_directory=str(self.root / "does-not-exist"))
        response = self._post("history:open_directory", record.pk)
        self.assertEqual(response.status_code, 400)
