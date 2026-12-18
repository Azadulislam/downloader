"""Tests for settings persistence and environment detection."""

from __future__ import annotations

import tempfile
from pathlib import Path

from django.test import TestCase, override_settings
from django.urls import reverse

from core.models import Setting
from core.services import environment_service


class TempRootMixin:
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


class SettingModelTests(TestCase):
    def test_load_creates_and_reuses_a_single_row(self):
        first = Setting.load()
        second = Setting.load()
        self.assertEqual(first.pk, 1)
        self.assertEqual(second.pk, 1)
        self.assertEqual(Setting.objects.count(), 1)


class EnvironmentServiceTests(TestCase):
    def test_yt_dlp_is_detected(self):
        status = environment_service.detect_yt_dlp()
        self.assertTrue(status.available)
        self.assertTrue(status.version)

    def test_report_has_all_tools(self):
        report = environment_service.get_environment_report(force=True)
        payload = report.to_dict()
        self.assertIn("ffmpeg", payload)
        self.assertIn("yt_dlp", payload)
        self.assertIn("js_runtime", payload)

    def test_environment_endpoint(self):
        response = self.client.get(reverse("core:environment_check"))
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn("ffmpeg", body)
        self.assertIn("merge_ready", body)


class SettingsViewTests(TempRootMixin, TestCase):
    def test_settings_page_renders(self):
        response = self.client.get(reverse("core:settings"))
        self.assertEqual(response.status_code, 200)

    def test_save_persists_valid_settings(self):
        target = self.root / "shows"
        response = self.client.post(
            reverse("core:settings_save"),
            {
                "output_directory": str(target),
                "default_quality": "720p",
                "max_concurrent": "2",
                "ffmpeg_path": "",
            },
        )
        self.assertEqual(response.status_code, 302)
        setting = Setting.load()
        self.assertEqual(setting.output_directory, str(target))
        self.assertEqual(setting.default_quality, "720p")
        self.assertEqual(setting.max_concurrent, 2)

    def test_save_rejects_directory_outside_root(self):
        response = self.client.post(
            reverse("core:settings_save"),
            {
                "output_directory": str(self.root.parent),
                "default_quality": "best",
                "max_concurrent": "1",
                "ffmpeg_path": "",
            },
        )
        self.assertEqual(response.status_code, 400)

    def test_save_rejects_out_of_range_concurrency(self):
        response = self.client.post(
            reverse("core:settings_save"),
            {
                "output_directory": str(self.root),
                "default_quality": "best",
                "max_concurrent": "9",
                "ffmpeg_path": "",
            },
        )
        self.assertEqual(response.status_code, 400)
