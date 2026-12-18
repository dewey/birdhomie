"""Tests for downloading UniFi Protect events."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import create_autospec, patch

from uiprotect import ProtectApiClient

from birdhomie import unifi
from birdhomie.config import Config


def _event(event_id, camera, start, end):
    to_ms = lambda d: int(d.timestamp() * 1000) if d else None
    return {
        "id": event_id,
        "modelKey": "event",
        "type": "motion",
        "score": 50,
        "start": to_ms(start),
        "end": to_ms(end),
        "camera": camera,
        "smartDetectTypes": [],
        "smartDetectEvents": [],
    }


def test_downloads_finished_events_for_configured_camera(client_empty_db, tmp_path):
    """Only finished events from the configured camera are downloaded."""
    config = Config.from_env()
    start = datetime(2026, 5, 1, 7, 30, tzinfo=UTC)
    end = start + timedelta(seconds=20)
    later = start + timedelta(minutes=5)

    # autospec fails the test if uiprotect drops or renames a method we call
    client = create_autospec(ProtectApiClient, instance=True)
    client.get_events_raw.return_value = [
        _event("wanted", config.ufp_camera_id, start, end),
        _event("other-camera", "another-camera", start, end),
        _event("ongoing", config.ufp_camera_id, later, None),
    ]
    client.get_camera_video.return_value = b"video-bytes"

    downloader = unifi.UnifiProtectDownloader(config)
    downloader._client = client
    with patch.object(unifi, "INPUT_DIR", tmp_path):
        downloaded = asyncio.run(downloader.download_recent_events())
    asyncio.run(downloader.close())

    assert downloaded == 1
    client.get_camera_video.assert_called_once_with(config.ufp_camera_id, start, end)
    assert (tmp_path / "unifi_2026-05-01_07-30-00.mp4").read_bytes() == b"video-bytes"
    assert unifi.get_sync_cursor() == later
    client.close_session.assert_called_once()
