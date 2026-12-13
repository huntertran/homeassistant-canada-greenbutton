"""Raise / clear a Home Assistant persistent notification about fetch status.

Best effort: never raises. If HA itself is unreachable the notification is lost,
and the failure is only in the journal (`journalctl -u 'greenbutton@*'`).
"""
from __future__ import annotations

import os
import socket
import sys

import requests


def _call(service: str, data: dict) -> None:
    base = os.environ.get("HA_BASE_URL", "").rstrip("/")
    token = os.environ.get("HA_TOKEN", "")
    if not base or not token:
        print(f"ha_notify: HA_BASE_URL/HA_TOKEN not set, skipping {service}", file=sys.stderr)
        return
    try:
        r = requests.post(
            f"{base}/api/services/persistent_notification/{service}",
            json=data,
            headers={"Authorization": f"Bearer {token}"},
            timeout=(5, 15),
        )
        r.raise_for_status()
    except requests.RequestException as err:
        print(f"ha_notify: {service} failed: {err}", file=sys.stderr)


def _notification_id(source: str) -> str:
    return f"greenbutton_fetch_{source}"


def notify_failure(source: str, err: BaseException | str) -> None:
    detail = str(err).strip() or type(err).__name__
    if len(detail) > 500:
        detail = detail[:500] + "…"
    host = socket.gethostname()
    _call(
        "create",
        {
            "notification_id": _notification_id(source),
            "title": f"GreenButton {source} fetch failed",
            "message": (
                f"`{detail}`\n\n"
                f"Host `{host}`. Logs: `journalctl -u greenbutton@{source} -e`. "
                f"Screenshots: `fetch_data/_diag/`."
            ),
        },
    )


def notify_success(source: str) -> None:
    """Dismiss an earlier failure notification, if any."""
    _call("dismiss", {"notification_id": _notification_id(source)})
