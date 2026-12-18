"""URL routes for the history application."""

from __future__ import annotations

from django.urls import path

from history import views

app_name = "history"

urlpatterns = [
    path("history/", views.history_page, name="list"),
    path("history/<int:pk>/retry/", views.retry_download, name="retry"),
    path("history/<int:pk>/delete/", views.delete_record, name="delete"),
    path("history/<int:pk>/open-file/", views.open_file, name="open_file"),
    path("history/<int:pk>/open-directory/", views.open_directory, name="open_directory"),
]
