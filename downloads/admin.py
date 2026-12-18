"""Admin registration for the downloads application."""

from __future__ import annotations

from django.contrib import admin

from downloads.models import Download


@admin.register(Download)
class DownloadAdmin(admin.ModelAdmin):
    list_display = ("task_id", "kind", "status", "title", "created_at", "completed_at")
    list_filter = ("status", "kind")
    search_fields = ("task_id", "title", "url", "playlist_title")
    readonly_fields = ("created_at",)
