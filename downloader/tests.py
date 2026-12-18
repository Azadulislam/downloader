"""Tests for URL validation, metadata extraction and format handling."""

from __future__ import annotations

from unittest import mock

import yt_dlp
from django.test import SimpleTestCase

from downloader.services import format_service, playlist_service, youtube_service

VIDEO_INFO = {
    "id": "dQw4w9WgXcQ",
    "title": "Example video",
    "thumbnail": "https://i.ytimg.com/vi/dQw4w9WgXcQ/maxresdefault.jpg",
    "duration": 212,
    "uploader": "Some Channel",
    "view_count": 1000,
    "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "availability": "public",
    "formats": [
        {
            "format_id": "137",
            "ext": "mp4",
            "height": 1080,
            "width": 1920,
            "fps": 30,
            "vcodec": "avc1.640028",
            "acodec": "none",
            "filesize": 104_857_600,
            "tbr": 4000,
        },
        {
            "format_id": "140",
            "ext": "m4a",
            "vcodec": "none",
            "acodec": "mp4a.40.2",
            "abr": 128,
            "filesize": 3_145_728,
        },
        {
            "format_id": "18",
            "ext": "mp4",
            "height": 360,
            "width": 640,
            "vcodec": "avc1.42001E",
            "acodec": "mp4a.40.2",
            "filesize": 10_485_760,
        },
        {"format_id": "sb0", "ext": "mhtml", "vcodec": "none", "acodec": "none", "format_note": "storyboard"},
    ],
}


class ParseUrlTests(SimpleTestCase):
    def test_watch_url_is_a_video(self):
        info = youtube_service.parse_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        self.assertEqual(info.kind, "video")
        self.assertEqual(info.video_id, "dQw4w9WgXcQ")
        self.assertEqual(info.canonical_video_url, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    def test_short_url_is_a_video(self):
        info = youtube_service.parse_url("https://youtu.be/dQw4w9WgXcQ")
        self.assertEqual(info.kind, "video")
        self.assertEqual(info.video_id, "dQw4w9WgXcQ")

    def test_shorts_url_is_a_video(self):
        info = youtube_service.parse_url("https://www.youtube.com/shorts/dQw4w9WgXcQ")
        self.assertEqual(info.video_id, "dQw4w9WgXcQ")

    def test_playlist_url_is_a_playlist(self):
        info = youtube_service.parse_url("https://www.youtube.com/playlist?list=PLabc123")
        self.assertEqual(info.kind, "playlist")
        self.assertEqual(info.playlist_id, "PLabc123")

    def test_video_with_list_parameter_is_a_video(self):
        info = youtube_service.parse_url(
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PLabc123"
        )
        self.assertEqual(info.kind, "video")
        self.assertEqual(info.video_id, "dQw4w9WgXcQ")
        self.assertEqual(info.playlist_id, "PLabc123")

    def test_non_youtube_host_is_rejected(self):
        with self.assertRaises(youtube_service.UrlValidationError):
            youtube_service.parse_url("https://vimeo.com/123456")

    def test_non_http_scheme_is_rejected(self):
        with self.assertRaises(youtube_service.UrlValidationError):
            youtube_service.parse_url("ftp://youtube.com/watch?v=dQw4w9WgXcQ")

    def test_empty_url_is_rejected(self):
        with self.assertRaises(youtube_service.UrlValidationError):
            youtube_service.parse_url("")


class FormatServiceTests(SimpleTestCase):
    def test_normalise_format_classifies_video_only(self):
        fmt = format_service.normalise_format(VIDEO_INFO["formats"][0])
        self.assertTrue(fmt["has_video"])
        self.assertFalse(fmt["has_audio"])
        self.assertEqual(fmt["kind"], "video only")
        self.assertTrue(fmt["filesize_display"])

    def test_normalise_format_classifies_audio_only(self):
        fmt = format_service.normalise_format(VIDEO_INFO["formats"][1])
        self.assertFalse(fmt["has_video"])
        self.assertTrue(fmt["has_audio"])
        self.assertEqual(fmt["kind"], "audio only")

    def test_build_format_options_excludes_storyboards_and_sorts(self):
        formats = format_service.build_format_options(VIDEO_INFO)
        ids = [f["format_id"] for f in formats]
        self.assertNotIn("sb0", ids)
        self.assertEqual(ids[0], "137")  # highest resolution first

    def test_build_presets_reflects_actual_availability(self):
        presets = {p["key"]: p for p in format_service.build_presets(VIDEO_INFO)}
        self.assertTrue(presets["best"]["available"])
        self.assertTrue(presets["best_mp4"]["available"])
        self.assertTrue(presets["1080p"]["available"])
        self.assertFalse(presets["720p"]["available"])
        self.assertTrue(presets["audio"]["available"])

    def test_resolve_preset_choice(self):
        choice = format_service.resolve_choice({"mode": "preset", "preset": "1080p"}, VIDEO_INFO)
        # Exact height: an unavailable quality must never silently fall back.
        self.assertEqual(choice.selector, "bestvideo[height=1080]+bestaudio/best[height=1080]")
        self.assertFalse(choice.audio_only)

    def test_resolve_video_only_format_merges_best_audio(self):
        choice = format_service.resolve_choice({"mode": "format", "format_id": "137"}, VIDEO_INFO)
        self.assertEqual(choice.selector, "137+bestaudio")
        self.assertTrue(choice.merge_required)
        self.assertFalse(choice.audio_only)

    def test_resolve_video_only_format_merges_chosen_audio(self):
        choice = format_service.resolve_choice(
            {"mode": "format", "format_id": "137", "audio_format_id": "140"}, VIDEO_INFO
        )
        self.assertEqual(choice.selector, "137+140")
        self.assertTrue(choice.merge_required)

    def test_resolve_video_only_format_rejects_unknown_audio(self):
        with self.assertRaises(format_service.FormatSelectionError):
            format_service.resolve_choice(
                {"mode": "format", "format_id": "137", "audio_format_id": "999"}, VIDEO_INFO
            )

    def test_resolve_format_rejects_selector_injection(self):
        # A value that is a *selector* (not a format id) must be rejected so it
        # can never be interpreted as extra yt-dlp filter syntax.
        with self.assertRaises(format_service.FormatSelectionError):
            format_service.resolve_choice({"mode": "format", "format_id": "137+140"}, VIDEO_INFO)

    def test_merge_selector_defaults_to_best_audio(self):
        self.assertEqual(format_service.merge_selector("137"), "137+bestaudio")
        self.assertEqual(format_service.merge_selector("137", "140"), "137+140")

    def test_validate_format_id_rejects_blank_and_selector_syntax(self):
        with self.assertRaises(format_service.FormatSelectionError):
            format_service.validate_format_id("")
        with self.assertRaises(format_service.FormatSelectionError):
            format_service.validate_format_id("bestvideo[height=1080]")

    def test_resolve_muxed_format_needs_no_merge(self):
        choice = format_service.resolve_choice({"mode": "format", "format_id": "18"}, VIDEO_INFO)
        self.assertEqual(choice.selector, "18")
        self.assertFalse(choice.merge_required)

    def test_resolve_audio_only_format_needs_no_merge(self):
        choice = format_service.resolve_choice({"mode": "format", "format_id": "140"}, VIDEO_INFO)
        self.assertEqual(choice.selector, "140")
        self.assertFalse(choice.merge_required)
        self.assertTrue(choice.audio_only)

    def test_resolve_unknown_format_raises(self):
        with self.assertRaises(format_service.FormatSelectionError):
            format_service.resolve_choice({"mode": "format", "format_id": "nope"}, VIDEO_INFO)

    def test_resolve_unknown_preset_raises(self):
        with self.assertRaises(format_service.FormatSelectionError):
            format_service.resolve_choice({"mode": "preset", "preset": "4320p"}, VIDEO_INFO)


class ExtractVideoInfoTests(SimpleTestCase):
    def test_extract_video_info_uses_provided_metadata(self):
        with mock.patch.object(yt_dlp, "YoutubeDL") as ydl_cls:
            ydl_cls.return_value.__enter__.return_value.extract_info.return_value = VIDEO_INFO
            data = youtube_service.extract_video_info(
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
            )

        self.assertEqual(data["type"], "video")
        self.assertEqual(data["title"], "Example video")
        self.assertEqual(data["duration_string"], "3:32")
        self.assertIn("mp4", data["extensions"])
        self.assertIn(1080, data["resolutions"])
        self.assertTrue(data["formats"])
        self.assertTrue(data["presets"])

    def test_extract_video_info_wraps_download_errors(self):
        with mock.patch.object(yt_dlp, "YoutubeDL") as ydl_cls:
            ydl_cls.return_value.__enter__.return_value.extract_info.side_effect = (
                yt_dlp.utils.DownloadError("ERROR: Private video")
            )
            with self.assertRaises(youtube_service.MetadataError) as ctx:
                youtube_service.extract_video_info("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        self.assertIn("private", str(ctx.exception).lower())


class ExtractPlaylistTests(SimpleTestCase):
    def _playlist_info(self, count: int) -> dict:
        entries = [
            {
                "id": f"vid{i:08d}",
                "title": f"Video {i}",
                "url": f"https://www.youtube.com/watch?v=vid{i:08d}",
                "duration": 60 + i,
            }
            for i in range(count)
        ]
        return {
            "_type": "playlist",
            "id": "PLabc123",
            "title": "My playlist",
            "uploader": "Channel",
            "webpage_url": "https://www.youtube.com/playlist?list=PLabc123",
            "playlist_count": count,
            "entries": entries,
        }

    def test_extract_playlist_flattens_entries(self):
        info = self._playlist_info(3)
        with mock.patch.object(yt_dlp, "YoutubeDL") as ydl_cls:
            ydl_cls.return_value.__enter__.return_value.extract_info.return_value = info
            data = playlist_service.extract_playlist(
                "https://www.youtube.com/playlist?list=PLabc123", limit=10
            )

        self.assertEqual(data["type"], "playlist")
        self.assertEqual(data["title"], "My playlist")
        self.assertEqual(data["video_count"], 3)
        self.assertEqual(data["loaded_count"], 3)
        self.assertFalse(data["truncated"])
        self.assertEqual(data["entries"][0]["index"], 1)
        self.assertEqual(data["entries"][0]["duration_string"], "1:00")
        self.assertTrue(data["entries"][0]["thumbnail"])

    def test_extract_playlist_marks_truncation(self):
        info = self._playlist_info(5)
        info["entries"] = info["entries"][:2]
        with mock.patch.object(yt_dlp, "YoutubeDL") as ydl_cls:
            ydl_cls.return_value.__enter__.return_value.extract_info.return_value = info
            data = playlist_service.extract_playlist(
                "https://www.youtube.com/playlist?list=PLabc123", limit=2
            )
        self.assertTrue(data["truncated"])
        self.assertEqual(data["video_count"], 5)
        self.assertEqual(data["loaded_count"], 2)
