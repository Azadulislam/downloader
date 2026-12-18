"""Admin registration for the core application."""

from __future__ import annotations

from django.contrib import admin

from core.models import Setting


@admin.register(Setting)
class SettingAdmin(admin.ModelAdmin):
    list_display = ("output_directory", "default_quality", "max_concurrent", "updated_at")
