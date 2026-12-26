"""Exercise the admission and lifetime of the real HA cloud recorder."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from custom_components.ezviz_cloud import camera
from homeassistant.components.camera.prefs import DynamicStreamSettings
from homeassistant.components.stream import create_stream
from homeassistant.components.stream.const import ATTR_SETTINGS, ATTR_STREAMS, RECORDER_PROVIDER
from homeassistant.components.stream.core import STREAM_SETTINGS_NON_LL_HLS, Segment
from homeassistant.components.stream.recorder import RecorderOutput
from homeassistant.exceptions import ServiceValidationError


@pytest.fixture
def cloud_recorder(hass, tmp_path, monkeypatch):
    """Use HA's providers and allowlist, without a transport or camera."""
    hass.config.components.add("stream")
    (tmp_path / "allowed").mkdir()
    hass.config.allowlist_external_dirs.add(str(tmp_path / "allowed"))
    hass.data["stream"] = {ATTR_SETTINGS: STREAM_SETTINGS_NON_LL_HLS, ATTR_STREAMS: []}
    stream = create_stream(hass, "https://stream.example.invalid", {}, DynamicStreamSettings())
    monkeypatch.setattr(stream, "start", AsyncMock())
    camera.EzvizCamera._wrap_cloud_recording(stream)
    return stream


async def test_cloud_recording_denied_path(cloud_recorder, tmp_path):
    """Do not create a provider or start playback on an unapproved path."""
    path = tmp_path / "denied.mp4"
    with pytest.raises(ServiceValidationError) as error:
        await cloud_recorder.async_record(str(path))
    assert error.value.translation_key == "path_not_allowed"
    assert not cloud_recorder.outputs()
    cloud_recorder.start.assert_not_awaited()
    assert not path.exists()


async def test_cloud_recording_preserves_existing_owner(cloud_recorder, tmp_path, monkeypatch):
    """A second request cannot take or clean up another recording's provider."""
    started = asyncio.Event()

    async def record(recorder):
        started.set()
        await recorder.recv()

    monkeypatch.setattr(RecorderOutput, "async_record", record)
    path = tmp_path / "allowed" / "first.mp4"
    owner = asyncio.create_task(cloud_recorder.async_record(str(path)))
    try:
        async with asyncio.timeout(2):
            await started.wait()
        provider = cloud_recorder.outputs()[RECORDER_PROVIDER]
        with pytest.raises(ServiceValidationError) as error:
            await cloud_recorder.async_record(str(path.with_name("second.mp4")))
        assert error.value.translation_key == "already_recording"
        assert cloud_recorder.outputs()[RECORDER_PROVIDER] is provider
        assert provider.video_path == str(path)
        assert not owner.done()
    finally:
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
    assert not cloud_recorder.outputs()


@pytest.mark.parametrize("early", [True, False])
async def test_cloud_recording_live_data_disarms_startup(
    cloud_recorder, tmp_path, monkeypatch, early
):
    """A segment at start or during recording hands timing over to HA."""

    def publish():
        recorder = cloud_recorder.outputs()[RECORDER_PROVIDER]
        recorder._async_put(Segment(1, b"", 0, datetime.now(UTC), ()))

    async def record(recorder):
        if not early:
            publish()
        assert recorder.last_segment is not None
        await asyncio.sleep(0.12)
        assert cloud_recorder.outputs()[RECORDER_PROVIDER] is recorder

    if early:
        cloud_recorder.start.side_effect = publish
    monkeypatch.setattr(camera, "CLOUD_RECORDING_STARTUP_TIMEOUT", 0.05)
    monkeypatch.setattr(RecorderOutput, "async_record", record)
    await cloud_recorder.async_record(str(tmp_path / "allowed" / "live.mp4"), duration=60)
    assert not cloud_recorder.outputs()
