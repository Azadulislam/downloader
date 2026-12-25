"""URL routes for the downloads application."""

from __future__ import annotations

from django.urls import path

from downloads import views

app_name = "downloads"

urlpatterns = [
    path("queue/", views.queue_page, name="queue"),
    path("api/downloads/", views.start_download, name="start"),
    path("api/downloads/retry-selected/", views.retry_selected, name="retry_selected"),
    path("api/downloads/<str:task_id>/", views.task_status, name="status"),
    path("api/downloads/<str:task_id>/cancel/", views.cancel_download, name="cancel"),
    path(
        "api/downloads/<str:task_id>/retry/<int:item_index>/",
        views.retry_playlist_item,
        name="retry_playlist_item",
    ),
    path("api/downloads/<str:task_id>/open-folder/", views.open_folder, name="open_folder"),
    path("api/queue/", views.queue_list, name="queue_list"),
    path("api/output-dirs/", views.output_dirs, name="output_dirs"),
]
