"""Views for the core application: home page, settings and status API."""

from __future__ import annotations

import logging

from django.contrib import messages
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_http_methods

from core.models import Setting
from core.services.environment_service import get_environment_report
from downloads.services import paths as path_service
from downloads.services.download_manager import get_manager

logger = logging.getLogger("core")


@require_GET
def home(request: HttpRequest) -> HttpResponse:
    """Landing page summarising application state."""
    setting = Setting.load()
    manager = get_manager()
    context = {
        "recent_tasks": manager.list_tasks(limit=5),
        "active_count": manager.active_count(),
        "pending_count": manager.pending_count(),
        "output_directory": setting.output_directory,
    }
    return render(request, "core/home.html", context)


@require_GET
def settings_page(request: HttpRequest) -> HttpResponse:
    """Display the settings form."""
    from downloader.services.format_service import PRESET_DEFINITIONS

    setting = Setting.load()
    context = {"setting": setting, "presets": PRESET_DEFINITIONS}
    return render(request, "core/settings.html", context)


@require_http_methods(["POST"])
def settings_save(request: HttpRequest) -> HttpResponse:
    """Persist settings submitted from the settings page."""
    setting = Setting.load()
    errors: list[str] = []

    raw_output = (request.POST.get("output_directory") or "").strip()
    if not raw_output:
        errors.append("Output directory cannot be empty.")
    else:
        try:
            resolved = path_service.validate_output_directory(raw_output, create=True)
            setting.output_directory = str(resolved)
        except path_service.InvalidPathError as exc:
            errors.append(str(exc))

    quality = (request.POST.get("default_quality") or "").strip()
    if quality:
        setting.default_quality = quality

    try:
        max_concurrent = int(request.POST.get("max_concurrent") or "1")
    except ValueError:
        errors.append("Concurrent downloads must be a whole number.")
    else:
        if not 1 <= max_concurrent <= 4:
            errors.append("Concurrent downloads must be between 1 and 4.")
        else:
            setting.max_concurrent = max_concurrent

    setting.ffmpeg_path = (request.POST.get("ffmpeg_path") or "").strip()

    if errors:
        for error in errors:
            messages.error(request, error)
        from downloader.services.format_service import PRESET_DEFINITIONS

        return render(
            request,
            "core/settings.html",
            {"setting": setting, "errors": errors, "presets": PRESET_DEFINITIONS},
            status=400,
        )

    setting.save()
    messages.success(request, "Settings saved.")
    return redirect("core:settings")


@require_GET
def environment_check(request: HttpRequest) -> JsonResponse:
    """Return detected external tool status as JSON.

    Pass ``?refresh=1`` to bypass the short-lived cache.
    """
    setting = Setting.load()
    override = setting.ffmpeg_path or None
    force = request.GET.get("refresh") in {"1", "true", "yes"}
    report = get_environment_report(force=force, ffmpeg_override=override)
    return JsonResponse(report.to_dict())
