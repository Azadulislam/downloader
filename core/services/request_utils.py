"""Small helpers shared by the JSON API views."""

from __future__ import annotations

import json
from typing import Any

from django.http import HttpRequest


def read_payload(request: HttpRequest) -> dict[str, Any]:
    """Read a JSON or form-encoded request body into a plain dict."""
    if request.content_type and "application/json" in request.content_type:
        try:
            data = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}
    return request.POST.dict()
