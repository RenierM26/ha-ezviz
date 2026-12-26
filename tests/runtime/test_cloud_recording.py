"""Exercise the admission and lifetime of the real HA cloud recorder."""

import asyncio
from datetime import UTC, datetime
from io import BytesIO
from threading import Event
from unittest.mock import AsyncMock, MagicMock

import av
import pytest

from custom_components.ezviz_cloud import camera
from homeassistant.components.camera.prefs import DynamicStreamSettings
from homeassistant.components.stream import create_stream
from homeassistant.components.stream.const import (
    ATTR_SETTINGS,
    ATTR_STREAMS,
    HLS_PROVIDER,
    RECORDER_PROVIDER,
)
from homeassistant.components.stream.core import STREAM_SETTINGS_NON_LL_HLS, Part, Segment
from homeassistant.components.stream.recorder import RecorderOutput
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .test_hardening import entities


@pytest.fixture
async def recording_camera(hass):
    """Keep an actual camera owner so tests can detach it mid-request."""
    _, _, data, target, _, _ = entities(hass)
    try:
        yield target
    finally:
        await data.async_close()


@pytest.fixture
def cloud_recorder(hass, tmp_path, monkeypatch, recording_camera):
    """Use HA's providers and allowlist, without a transport or camera."""
    hass.config.components.add("stream")
    (tmp_path / "allowed").mkdir()
    hass.config.allowlist_external_dirs.add(str(tmp_path / "allowed"))
    hass.data["stream"] = {ATTR_SETTINGS: STREAM_SETTINGS_NON_LL_HLS, ATTR_STREAMS: []}
    stream = create_stream(hass, "https://stream.example.invalid", {}, DynamicStreamSettings())
    monkeypatch.setattr(stream, "start", AsyncMock())
    recording_camera.stream = stream
    recording_camera._wrap_cloud_recording(stream)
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


@pytest.mark.parametrize("live", [False, True])
async def test_cloud_recording_preserves_existing_owner(
    cloud_recorder, tmp_path, monkeypatch, live
):
    """Protect the original owner both before and after its first live segment."""
    started = asyncio.Event()

    def start():
        if live:
            Segment(1, b"", 0, datetime.now(UTC), tuple(cloud_recorder.outputs().values()))
        else:
            started.set()

    async def record(recorder):
        assert live
        started.set()
        await recorder.recv()

    cloud_recorder.start.side_effect = start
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
        assert recorder.last_segment is not None
        await asyncio.sleep(0.12)
        assert cloud_recorder.outputs()[RECORDER_PROVIDER] is recorder

    if early:
        cloud_recorder.start.side_effect = publish
    else:
        cloud_recorder.start.side_effect = lambda: asyncio.get_running_loop().call_soon(publish)
    monkeypatch.setattr(camera, "CLOUD_RECORDING_STARTUP_TIMEOUT", 0.05)
    monkeypatch.setattr(RecorderOutput, "async_record", record)
    await cloud_recorder.async_record(str(tmp_path / "allowed" / "live.mp4"), duration=60)
    assert not cloud_recorder.outputs()


def pause_validation(hass, monkeypatch, path):
    """Stop the real executor path check before the provider is created."""
    entered = asyncio.Event()
    release = Event()
    validate = type(hass.config).is_allowed_path

    def paused(config, filename):
        allowed = validate(config, filename)
        if filename == str(path):
            hass.loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
        return allowed

    monkeypatch.setattr(type(hass.config), "is_allowed_path", paused)
    return entered, release


async def test_lookback_contiguous_across_validation(hass, cloud_recorder, tmp_path, monkeypatch):
    """The last segment announced before admission is not sent to the new output."""
    hls = cloud_recorder.add_provider(HLS_PROVIDER)
    path = tmp_path / "allowed" / "continuous.mp4"
    entered, release = pause_validation(hass, monkeypatch, path)
    sequences = []

    def publish(index):
        return Segment(index, b"", 0, datetime.now(UTC), tuple(cloud_recorder.outputs().values()))

    async def record(recorder):
        if recorder.last_sequence != 12:
            await recorder.recv()
        sequences.extend(recorder.sequences)

    monkeypatch.setattr(RecorderOutput, "async_record", record)
    cloud_recorder.start.side_effect = lambda: hass.loop.call_soon(publish, 12)
    publish(10)
    task = asyncio.create_task(cloud_recorder.async_record(str(path), lookback=30))
    try:
        async with asyncio.timeout(3):
            await entered.wait()
            publish(11)
            await hls.recv()
            assert hls.sequences == [10, 11]
            assert RECORDER_PROVIDER not in cloud_recorder.outputs()
            release.set()
            await task
        assert hls.sequences == [10, 11, 12]
        assert sequences == [10, 11, 12]
        assert cloud_recorder.outputs() == {HLS_PROVIDER: hls}
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await cloud_recorder.remove_provider(hls)


@pytest.mark.parametrize(
    ("prior", "lookback", "live", "expected"),
    [
        ([10], 30, [12], [10, 11, 12]),
        ([10], 30, [12, 13], [10, 11, 12, 13]),
        ([10], 0, [12], [11, 12]),
        ([6, 7, 8, 9, 10], 30, [12, 13], [7, 8, 9, 10, 11, 12, 13]),
    ],
)
async def test_queued_hls_tail_before_first_live_segment(
    cloud_recorder, tmp_path, monkeypatch, prior, lookback, live, expected
):
    """A queued HLS-only callback can run just after recorder registration."""
    hls = cloud_recorder.add_provider(HLS_PROVIDER)
    add = cloud_recorder.add_provider
    sequences = []

    def publish(index):
        Segment(index, b"", 0, datetime.now(UTC), tuple(cloud_recorder.outputs().values()))

    def register(*args, **kwargs):
        # Snapshot the worker's outputs before admission. Segment.put schedules
        # delivery on the loop, so HLS does not yet show 11 at registration.
        publish(11)
        assert hls.last_sequence == 10
        return add(*args, **kwargs)

    async def record(recorder):
        if recorder.last_sequence != live[-1]:
            await recorder.recv()
        sequences.extend(recorder.sequences)

    def start():
        for index in live:
            publish(index)

    try:
        for index in prior:
            publish(index)
        await hls.recv()
        monkeypatch.setattr(cloud_recorder, "add_provider", register)
        monkeypatch.setattr(RecorderOutput, "async_record", record)
        cloud_recorder.start.side_effect = start
        async with asyncio.timeout(2):
            await cloud_recorder.async_record(
                str(tmp_path / "allowed" / "queued.mp4"), lookback=lookback
            )
        assert hls.last_sequence == live[-1]
        assert sequences == expected
        assert cloud_recorder.outputs() == {HLS_PROVIDER: hls}
    finally:
        await cloud_recorder.remove_provider(hls)


def synthetic_mp4():
    """Return a small, self-contained H.264 segment for Core's real MP4 writer."""
    output = BytesIO()
    with av.open(output, mode="w", format="mp4") as muxer:
        video = muxer.add_stream("libx264", rate=10)
        video.width, video.height = 96, 64
        video.pix_fmt = "yuv420p"
        video.options = {"preset": "ultrafast", "tune": "zerolatency"}
        frame = av.VideoFrame(96, 64, "yuv420p")
        for plane in frame.planes:
            plane.update(bytes(plane.buffer_size))
        for index in range(10):
            frame.pts = index
            muxer.mux(video.encode(frame))
        muxer.mux(video.encode())
    return output.getvalue()


async def test_stalled_lookback_leaves_no_files_and_can_record(
    hass, cloud_recorder, tmp_path, monkeypatch
):
    """History alone cannot open a file; a live retry writes all three segments."""
    body = await hass.async_add_executor_job(synthetic_mp4)
    hls = cloud_recorder.add_provider(HLS_PROVIDER)
    folder = tmp_path / "allowed"

    def publish(index):
        Segment(
            index,
            b"",
            index,
            datetime.now(UTC),
            tuple(cloud_recorder.outputs().values()),
            duration=1,
            parts=[Part(1, True, body)],
        )

    def frames():
        with av.open(str(folder / "live.mp4")) as recording:
            return sum(1 for _ in recording.decode(video=0))

    try:
        publish(10)
        publish(11)
        await hls.recv()
        assert hls.sequences == [10, 11]
        monkeypatch.setattr(camera, "CLOUD_RECORDING_STARTUP_TIMEOUT", 0.15)
        for index in range(2):
            with pytest.raises(HomeAssistantError, match="recording did not start"):
                await cloud_recorder.async_record(str(folder / f"cold-{index}.mp4"))
            assert cloud_recorder.outputs() == {HLS_PROVIDER: hls}
            assert not list(folder.iterdir())

        cloud_recorder.start.side_effect = lambda: publish(12)
        async with asyncio.timeout(4):
            await cloud_recorder.async_record(str(folder / "live.mp4"), duration=1)
        assert list(folder.iterdir()) == [folder / "live.mp4"]
        assert await hass.async_add_executor_job(frames) == 30
    finally:
        await cloud_recorder.remove_provider(hls)


@pytest.mark.parametrize("stop", ["detach", "remove", "shutdown"])
async def test_stopped_during_validation_never_restarts(
    hass, cloud_recorder, recording_camera, tmp_path, monkeypatch, stop
):
    """A pending recording cannot create an output or revive a detached stream."""
    path = tmp_path / "allowed" / "stopped.mp4"
    entered, release = pause_validation(hass, monkeypatch, path)
    add = MagicMock(wraps=cloud_recorder.add_provider)
    monkeypatch.setattr(cloud_recorder, "add_provider", add)
    monkeypatch.setattr(RecorderOutput, "async_record", AsyncMock())
    task = asyncio.create_task(cloud_recorder.async_record(str(path)))
    try:
        async with asyncio.timeout(3):
            await entered.wait()
            if stop == "detach":
                await recording_camera._async_stop_stream()
            elif stop == "remove":
                await recording_camera._async_remove_stream()
            else:
                recording_camera.coordinator.begin_shutdown()
            release.set()
            result = await asyncio.gather(task, return_exceptions=True)
        cloud_recorder.start.assert_not_awaited()
        add.assert_not_called()
        assert isinstance(result[0], HomeAssistantError)
        assert not cloud_recorder.outputs()
        assert not path.exists()
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
