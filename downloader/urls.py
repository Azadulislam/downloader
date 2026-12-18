"""URL routes for the downloader application."""

from __future__ import annotations

from django.urls import path

from downloader import views

app_name = "downloader"

urlpatterns = [
    path("video/", views.video_page, name="video"),
    path("playlist/", views.playlist_page, name="playlist"),
    path("api/analyze/", views.analyze, name="analyze"),
]
