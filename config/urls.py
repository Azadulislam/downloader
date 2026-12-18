"""Root URL configuration for the local downloader project."""

from __future__ import annotations

from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("", include("core.urls")),
    path("", include("downloader.urls")),
    path("", include("downloads.urls")),
    path("", include("history.urls")),
]
