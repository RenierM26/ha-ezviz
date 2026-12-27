"""Native HA channel targets, isolated captures, images, options and notifications."""

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib import import_module
from io import BytesIO
import json
import logging
from pathlib import Path
from struct import pack
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import custom_components
from custom_components.ezviz_cloud import (
    camera,
    config_flow,
    event,
    image,
    light,
    media_source as media,
    mqtt,
    sensor,
    switch,
    views,
)
from custom_components.ezviz_cloud.channels import (
    CONF_LENS_RTSP_PATHS,
    async_add_channel_entities,
)
from custom_components.ezviz_cloud.const import DOMAIN
from custom_components.ezviz_cloud.coordinator import EzvizDataUpdateCoordinator
from custom_components.ezviz_cloud.image import httpx
from PIL import Image
from pyezvizapi.devices.channels import camera_channels
from pyezvizapi.devices.snapshot import CameraState, DeviceSnapshot
import pytest
import requests

from homeassistant import loader
from homeassistant.components.camera import CameraEntityFeature
from homeassistant.components.camera.prefs import DynamicStreamSettings
from homeassistant.components.media_source import Unresolvable
from homeassistant.components.stream import Stream, core as stream_core
from homeassistant.components.stream.const import (
    ATTR_SETTINGS,
    ATTR_STREAMS,
    HLS_PROVIDER,
)
from homeassistant.components.stream.core import STREAM_SETTINGS_NON_LL_HLS
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import EntityPlatform

from tests.runtime.core_policy.test_ptz_position import camera_target

PUSH_FIXTURES = Path(__file__).parents[1] / "fixtures" / "push"


@pytest.fixture(autouse=True)
def integration(hass: HomeAssistant) -> None:
    """Load actual metadata without setting up an account or any network transport."""
    loader.async_setup(hass)
    component = loader.Integration.resolve_from_root(hass, custom_components, DOMAIN)
    assert component is not None
    hass.data[loader.DATA_INTEGRATIONS][DOMAIN] = component
    hass.data[loader.DATA_COMPONENTS][f"{DOMAIN}.config_flow"] = config_flow


def dual(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> tuple[
    EzvizDataUpdateCoordinator, camera.EzvizCamera, list[requests.PreparedRequest]
]:
    """Use synthetic metadata and real published/candidate SDK serializers."""
    coordinator, legacy, sent, _ = camera_target(hass, monkeypatch)
    coordinator.data["CAM001"]["supportExt"] = {"724": "1"}
    coordinator.data["CAM001"]["resourceInfos"] = [
        {"resourceIdentifier": "Video", "localIndex": 1},
        {"resourceIdentifier": "Video_1", "localIndex": "2"},
    ]
    coordinator.inventory_data = {"CAM001": dict(coordinator.data["CAM001"])}
    coordinator.config_entry.runtime_data = SimpleNamespace(coordinator=coordinator)
    return coordinator, legacy, sent


async def add(hass: HomeAssistant, entity: Entity, domain: str) -> EntityPlatform:
    """Exercise the native platform, registry identities and translations."""
    platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain=domain,
        platform_name=DOMAIN,
        platform=None,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    platform.config_entry = entity.coordinator.config_entry
    await platform.platform_data.async_load_translations()
    await platform.async_add_entities([entity])
    return platform


@pytest.mark.parametrize("direct", [None, " 01 "])
async def test_original_camera_auto_ptz_preserves_direct_precedence(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, direct: str | None
) -> None:
    """The original target preserves direct PTZ or uses the reported Lens 1."""
    coordinator, _, sent = dual(hass, monkeypatch)
    if direct is not None:
        coordinator.data["CAM001"]["supportExt"]["586"] = direct
    entry = coordinator.config_entry
    added: list[camera.EzvizCamera] = []
    platforms = []
    try:
        await camera.async_setup_entry(hass, entry, added.extend)
        for entity in tuple(added):
            platform = await add(hass, entity, "camera")
            platforms.append(platform)
        primary = added[0]
        await primary.async_ptz_control_coordinates(0.25, 0.75)
        resource = "Video" if direct is None else "Video_1"
        assert sent[-1].url.endswith(f"/{resource}/1/PTZManualCtrl/CtrlPTZ3DPosition")
        await primary.async_ptz_control_coordinates(0.25, 0.75, "1")
        assert sent[-1].url.endswith("/Video/1/PTZManualCtrl/CtrlPTZ3DPosition")
        coordinator.data["CAM001"]["resourceInfos"].pop(0)
        if direct is None:
            with pytest.raises(ServiceValidationError):
                await primary.async_ptz_control_coordinates(0.25, 0.75)
            assert len(sent) == 2
        else:
            await primary.async_ptz_control_coordinates(0.25, 0.75)
            assert sent[-1].url.endswith("/Video_1/1/PTZManualCtrl/CtrlPTZ3DPosition")
        await primary.async_ptz_control_coordinates(0.25, 0.75, "2")
        assert sent[-1].url.endswith("/Video_1/2/PTZManualCtrl/CtrlPTZ3DPosition")
    finally:
        for platform in platforms:
            await platform.async_reset()
        await coordinator.async_close()


@pytest.mark.parametrize("lens", ["1", "2"])
async def test_channel_target_binds_ptz_and_keeps_legacy_identity(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, lens: str
) -> None:
    """A lens camera's automatic action never depends on resource ordering."""
    coordinator, legacy, sent = dual(hass, monkeypatch)
    channel = next(
        c for c in camera_channels(coordinator.data["CAM001"]) if c.local_index == lens
    )
    entity = camera.EzvizChannelCamera(hass, coordinator, "CAM001", channel)
    platform = await add(hass, entity, "camera")
    try:
        assert legacy.unique_id == "CAM001"
        assert entity.unique_id == f"CAM001_channel_{channel.key}"
        assert entity.device_info == legacy.device_info
        assert f"Lens {lens}" in hass.states.get(entity.entity_id).name
        assert not entity.supported_features & CameraEntityFeature.STREAM
        assert await entity.async_create_stream() is None
        assert "motion_detection" not in entity.state_attributes
        coordinator.data["CAM001"]["resourceInfos"].reverse()
        await entity.async_ptz_control_coordinates(0.25, 0.75)
        assert len(sent) == 1
        assert sent[0].url.endswith(
            f"/{channel.resource_identifier}/{lens}/PTZManualCtrl/CtrlPTZ3DPosition"
        )
        with pytest.raises(ServiceValidationError):
            await entity.async_ptz_control_coordinates(
                0.25, 0.75, "2" if lens == "1" else "1"
            )
        with pytest.raises(ServiceValidationError):
            await entity.async_enable_motion_detection()
        with pytest.raises(ServiceValidationError):
            await entity.async_disable_motion_detection()
        coordinator.data["CAM001"]["resourceInfos"] = []
        assert not entity.available
        with pytest.raises(HomeAssistantError):
            await entity.async_ptz_control_coordinates(0.25, 0.75)
        assert len(sent) == 1
    finally:
        await platform.async_reset()
        await coordinator.async_close()


async def test_capture_only_updates_the_target_lens_snapshot(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Actual SDK capture URLs and HA subscriptions are channel-scoped."""
    coordinator, _, sent = dual(hass, monkeypatch)
    entry = coordinator.config_entry
    cameras: list[camera.EzvizCamera] = []
    images: list[image.EzvizLastMotion] = []
    await camera.async_setup_entry(hass, entry, cameras.extend)
    await image.async_setup_entry(hass, entry, images.extend)
    primary, secondary = cameras
    snapshots = [entity for entity in images if isinstance(entity, image.EzvizSnapshot)]
    platforms = []

    def send(method: str, url: str, **_kwargs: object) -> requests.Response:
        request = requests.Request(method, url).prepare()
        sent.append(request)
        response = requests.Response()
        response.status_code = 200
        channel_number = url.split("/")[-2]
        response._content = json.dumps(
            {
                "meta": {"code": 200},
                "captureInfo": {
                    "picUrl": f"https://images.example.invalid/lens{channel_number}"
                },
            }
        ).encode()
        return response

    monkeypatch.setattr(coordinator.ezviz_client._session, "request", send)
    try:
        assert [entity.unique_id for entity in snapshots] == [
            "CAM001_snapshot",
            "CAM001_channel_Video_1:2_snapshot",
        ]
        primary_snapshot, secondary_snapshot = snapshots
        platforms.extend([await add(hass, entity, "camera") for entity in cameras])
        platforms.extend([await add(hass, entity, "image") for entity in snapshots])

        result = await primary.async_capture_picture()
        await hass.async_block_till_done()
        assert len(sent) == 1 and sent[0].url.endswith("/CAM001/1/capture")
        assert primary_snapshot.image_url == result["picture_url"]
        assert secondary_snapshot.image_url is None

        secondary_result = await secondary.async_capture_picture()
        await hass.async_block_till_done()
        assert len(sent) == 2 and sent[1].url.endswith("/CAM001/2/capture")
        assert primary_snapshot.image_url == result["picture_url"]
        assert secondary_snapshot.image_url == secondary_result["picture_url"]
        body = jpeg("blue")

        async def get(url: str, **_kwargs: object) -> httpx.Response:
            return httpx.Response(200, content=body, request=httpx.Request("GET", url))

        download = AsyncMock(side_effect=get)
        monkeypatch.setattr(
            image, "get_async_client", lambda _hass: SimpleNamespace(get=download)
        )
        assert await secondary_snapshot.async_image() == body
        rows = coordinator.data["CAM001"]["resourceInfos"]
        missing = rows.pop()
        assert not secondary_snapshot.available
        assert await secondary_snapshot.async_image() is None
        rows.append(missing)
        assert await secondary_snapshot.async_image() == body
        download.assert_awaited_once()
        for entity in snapshots:
            assert "images.example.invalid" not in json.dumps(
                hass.states.get(entity.entity_id).as_dict(), default=str
            )
        coordinator.begin_shutdown()
        with pytest.raises(HomeAssistantError):
            await secondary.async_capture_picture()
        assert len(sent) == 2
    finally:
        for platform in platforms:
            await platform.async_reset()
        await coordinator.async_close()


async def test_lens_stream_is_explicit_and_does_not_replace_primary(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither cloud IDs nor the primary RTSP path invent a second lens feed."""
    coordinator, legacy, _ = dual(hass, monkeypatch)
    channel = camera_channels(coordinator.data["CAM001"])[1]
    entry = coordinator.config_entry
    original = {
        "username": "user",
        "enc_key": "synthetic",
        "rtsp_stream_path": "/legacy",
    }
    hass.config_entries.async_update_entry(
        entry, options={"cameras": {"CAM001": original}}
    )
    target = camera.EzvizChannelCamera(hass, coordinator, "CAM001", channel)
    assert await legacy.stream_source()
    assert not target.supported_features
    assert await target.async_create_stream() is None
    options = {**original, CONF_LENS_RTSP_PATHS: {channel.key: "/verified/lens2"}}
    hass.config_entries.async_update_entry(
        entry, options={"cameras": {"CAM001": options}}
    )
    assert (await target.stream_source()).endswith("/verified/lens2")
    assert (await legacy.stream_source()).endswith("/legacy")
    assert target.supported_features & CameraEntityFeature.STREAM
    assert "synthetic" not in str(target.extra_state_attributes)
    await coordinator.async_close()


@pytest.mark.parametrize("preload", [False, True])
async def test_lens_stream_checks_health_under_lock_and_recovers_its_route(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, preload: bool
) -> None:
    """Stop the worker and cancel old HLS timers before reusing the stream."""
    coordinator, _, _ = dual(hass, monkeypatch)
    entry = coordinator.config_entry
    hass.config_entries.async_update_entry(
        entry,
        options={
            "cameras": {"CAM001": {CONF_LENS_RTSP_PATHS: {"Video_1:2": "/second"}}}
        },
    )
    channel = camera_channels(coordinator.data["CAM001"])[1]
    target = camera.EzvizChannelCamera(hass, coordinator, "CAM001", channel)
    platform = await add(hass, target, "camera")

    streams: list[Stream] = []
    hass.config.components.add("stream")
    hass.data["stream"] = {
        ATTR_SETTINGS: STREAM_SETTINGS_NON_LL_HLS,
        ATTR_STREAMS: streams,
    }
    requesting_prefs, release_prefs = asyncio.Event(), asyncio.Event()
    prefs = DynamicStreamSettings(preload_stream=preload)
    idle_handles: list[asyncio.TimerHandle] = []

    def schedule_idle(
        _hass: HomeAssistant, delay: float, action: Callable[[datetime], None]
    ) -> Callable[[], None]:
        handle = hass.loop.call_later(delay, action, datetime.now(UTC))
        idle_handles.append(handle)
        return handle.cancel

    async def get_prefs(_hass: HomeAssistant, _entity_id: str) -> DynamicStreamSettings:
        requesting_prefs.set()
        await release_prefs.wait()
        return prefs

    def transport(
        _source: str,
        _options: object,
        _settings: object,
        _state: object,
        _converter: object,
        interrupt: Event,
    ) -> None:
        interrupt.wait()

    camera_module = import_module(camera.Camera.__module__)
    monkeypatch.setattr(camera_module, "get_dynamic_camera_stream_settings", get_prefs)
    monkeypatch.setattr(
        import_module("homeassistant.components.stream.worker"),
        "stream_worker",
        transport,
    )
    monkeypatch.setattr(stream_core, "async_call_later", schedule_idle)
    try:
        async with target._stream_lifecycle_lock:
            request = asyncio.create_task(target.async_create_stream())
            await asyncio.sleep(0)
            coordinator.last_update_success = False
        assert await request is None
        assert not streams

        coordinator.last_update_success = True
        request = asyncio.create_task(target.async_create_stream())
        async with asyncio.timeout(2):
            await requesting_prefs.wait()
        coordinator.last_update_success = False
        release_prefs.set()
        assert await request is None
        assert len(streams) == 1
        assert target.stream is None

        coordinator.last_update_success = True
        original = streams[0]
        rows = coordinator.data["CAM001"]["resourceInfos"]
        for last_octet in (2, 3, 4):
            assert await target.async_create_stream() is original
            assert original.dynamic_stream_settings is prefs
            output = original.add_provider(HLS_PROVIDER)
            output.idle_timer.start()
            idle_handle = idle_handles[-1]
            assert not idle_handle.cancelled()
            await original.start()
            worker = original._thread
            assert worker is not None and worker.is_alive()

            sibling = rows.pop()
            coordinator.async_update_listeners()
            await hass.async_block_till_done()
            assert not worker.is_alive()
            assert target.stream is None
            assert await target.async_create_stream() is None

            coordinator.data["CAM001"]["local_ip"] = f"192.0.2.{last_octet}"
            rows.append(sibling)
            coordinator.async_update_listeners()
            assert await target.async_create_stream() is original
            assert original.source.endswith(f"192.0.2.{last_octet}:554/second")
            assert streams == [original]
            assert idle_handle.cancelled()
            assert HLS_PROVIDER not in original.outputs()
    finally:
        release_prefs.set()
        await platform.async_reset()
        await coordinator.async_close()


@pytest.mark.parametrize("cancel_request", [False, True])
async def test_lost_route_stops_core_worker_during_source_restart(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, cancel_request: bool
) -> None:
    """A Core worker already committed to a restart cannot lose the stop signal."""
    coordinator, _, _ = dual(hass, monkeypatch)
    hass.config_entries.async_update_entry(
        coordinator.config_entry,
        options={
            "cameras": {"CAM001": {CONF_LENS_RTSP_PATHS: {"Video_1:2": "/second"}}}
        },
    )
    channel = camera_channels(coordinator.data["CAM001"])[1]
    target = camera.EzvizChannelCamera(hass, coordinator, "CAM001", channel)
    platform = await add(hass, target, "camera")
    stream = Stream(
        hass,
        await target.stream_source(),
        {},
        STREAM_SETTINGS_NON_LL_HLS,
        DynamicStreamSettings(preload_stream=True),
    )
    if not hasattr(stream, "_thread_quit"):
        await platform.async_reset()
        await coordinator.async_close()
        pytest.skip("Core no longer clears a shared quit signal during source restart")
    target.stream = stream
    output = stream.add_provider(HLS_PROVIDER)
    output.idle_timer.start()
    cleanup = MagicMock(wraps=output.cleanup)
    monkeypatch.setattr(output, "cleanup", cleanup)
    entered, clearing, stopping = asyncio.Event(), asyncio.Event(), asyncio.Event()
    release_clear = Event()
    cleared = asyncio.Event()
    clear = stream._thread_quit.clear
    stop = stream.stop

    def transport(
        _source: str,
        _options: object,
        _settings: object,
        _state: object,
        _converter: object,
        quit_event: Event,
    ) -> None:
        hass.loop.call_soon_threadsafe(entered.set)
        quit_event.wait()

    def clear_for_restart() -> None:
        if entered.is_set():
            hass.loop.call_soon_threadsafe(clearing.set)
            release_clear.wait()
            clear()
            hass.loop.call_soon_threadsafe(cleared.set)
            return
        clear()

    async def stop_stream() -> None:
        stopping.set()
        await stop()

    worker_module = import_module("homeassistant.components.stream.worker")
    monkeypatch.setattr(worker_module, "stream_worker", transport)
    monkeypatch.setattr(stream._thread_quit, "clear", clear_for_restart)
    monkeypatch.setattr(stream, "stop", stop_stream)
    request: asyncio.Task[Stream | None] | None = None
    recovery: asyncio.Task[Stream | None] | None = None
    try:
        await stream.start()
        worker = stream._thread
        assert worker is not None
        async with asyncio.timeout(2):
            await entered.wait()
            coordinator.data["CAM001"]["local_ip"] = "192.0.2.20"
            target._refresh_stream_source()
            await clearing.wait()
            sibling = coordinator.data["CAM001"]["resourceInfos"].pop()
            request = asyncio.create_task(target.async_create_stream())
            await stopping.wait()
            if cancel_request:
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
            coordinator.data["CAM001"]["resourceInfos"].append(sibling)
            recovery = asyncio.create_task(target.async_create_stream())
            await asyncio.sleep(0)
            assert not recovery.done()
            cleanup.assert_not_called()
            release_clear.set()
            assert await asyncio.shield(recovery) is stream
            if not cancel_request:
                assert await request is None
        assert not worker.is_alive()
        cleanup.assert_called_once_with()
        assert not stream.outputs()
    finally:
        release_clear.set()
        if clearing.is_set():
            await cleared.wait()
        stream._thread_quit.set()
        pending = [task for task in (request, recovery) if task is not None]
        await asyncio.gather(*pending, return_exceptions=True)
        await platform.async_reset()
        await stop()
        output.idle_timer.clear()
        await coordinator.async_close()


def jpeg(color: str) -> bytes:
    """Create distinguishable valid synthetic frames."""
    with BytesIO() as output, Image.new("RGB", (8, 8), color) as frame:
        frame.save(output, format="JPEG")
        return output.getvalue()


type RtspLens = tuple[EzvizDataUpdateCoordinator, camera.EzvizChannelCamera]


@pytest.fixture
async def rtsp_lens(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[RtspLens]:
    """An additional lens with a configured RTSP route."""
    coordinator, _, _ = dual(hass, monkeypatch)
    hass.config_entries.async_update_entry(
        coordinator.config_entry,
        options={
            "cameras": {"CAM001": {CONF_LENS_RTSP_PATHS: {"Video_1:2": "/second"}}}
        },
    )
    channel = camera_channels(coordinator.data["CAM001"])[1]
    target = camera.EzvizChannelCamera(hass, coordinator, "CAM001", channel)
    target.hass = hass
    try:
        yield coordinator, target
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize("change", ["missing", "unhealthy", "new_source"])
async def test_rtsp_preview_discards_frames_from_a_stale_lens(
    rtsp_lens: RtspLens, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """A frame already being grabbed must not outlive its route or lens health."""
    coordinator, target = rtsp_lens
    frame = jpeg("blue")

    async def grab(*_args: object, **_kwargs: object) -> bytes:
        if change == "missing":
            coordinator.data["CAM001"]["resourceInfos"].pop()
        elif change == "unhealthy":
            coordinator.last_update_success = False
        else:
            coordinator.data["CAM001"]["local_ip"] = "192.0.2.20"
        return frame

    monkeypatch.setattr(camera.ffmpeg, "async_get_image", grab)
    assert await target.async_camera_image() is None


async def test_concurrent_rtsp_previews_share_only_matching_frame_grabs(
    rtsp_lens: RtspLens, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled viewer does not cancel a shared grab or cache a stale frame."""
    _, target = rtsp_lens
    frame = jpeg("blue")
    first_started = asyncio.Event()
    resized_started = asyncio.Event()
    release = asyncio.Event()

    async def grab(
        _hass: HomeAssistant, _source: str, *, width: int, height: int
    ) -> bytes:
        if (width, height) == (320, 240):
            first_started.set()
        else:
            resized_started.set()
        await release.wait()
        return frame

    ffmpeg_image = AsyncMock(side_effect=grab)
    monkeypatch.setattr(camera.ffmpeg, "async_get_image", ffmpeg_image)
    first = asyncio.create_task(target.async_camera_image(320, 240))
    tasks = [first]
    try:
        async with asyncio.timeout(2):
            await first_started.wait()
            second = asyncio.create_task(target.async_camera_image(320, 240))
            resized = asyncio.create_task(target.async_camera_image(640, 480))
            tasks.extend((second, resized))
            await resized_started.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert ffmpeg_image.await_count == 2
        release.set()
        assert await asyncio.gather(second, resized) == [frame, frame]
        assert await target.async_camera_image(320, 240) == frame
        assert ffmpeg_image.await_count == 3
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_slow_rtsp_preview_falls_back_without_blocking_cloud_shutdown(
    hass: HomeAssistant, rtsp_lens: RtspLens, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The normal HA image request falls back while the shared grab is pending."""
    coordinator, target = rtsp_lens
    platform = await add(hass, target, "camera")
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    still = jpeg("blue")
    coordinator.merge_mqtt_update(
        "CAM001",
        {
            "ext": {
                "channel_type": 1,
                "channel_no": 2,
                "image": "https://example.invalid/still",
            }
        },
    )

    async def grab(*_args: object, **_kwargs: object) -> bytes:
        started.set()
        try:
            await release.wait()
            return jpeg("red")
        finally:
            finished.set()

    ffmpeg_image = AsyncMock(side_effect=grab)
    monkeypatch.setattr(camera.ffmpeg, "async_get_image", ffmpeg_image)
    monkeypatch.setattr(camera, "RTSP_PREVIEW_TIMEOUT", 0.05, raising=False)
    monkeypatch.setattr(camera, "async_channel_image", AsyncMock(return_value=still))
    camera_component = import_module("homeassistant.components.camera")
    try:
        async with asyncio.timeout(2):
            preview = await camera_component._async_get_image(target, 1, 320, 240)
            assert preview.content == still
            assert started.is_set() and not finished.is_set()
            await platform.async_reset()
            await coordinator.async_close()
        assert not finished.is_set()
        ffmpeg_image.assert_awaited_once()
    finally:
        release.set()
        if started.is_set():
            await finished.wait()
        await platform.async_reset()


async def test_malformed_cloud_url_falls_through_to_alternate_lens_still(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An invalid preferred URL cannot block the next verified still."""
    coordinator, _, _ = dual(hass, monkeypatch)
    valid_url = "https://images.example.invalid/poll"
    malformed_url = "https://images.example.invalid:bad/push"
    coordinator.inventory_data["CAM001"]["last_alarm_pic"] = valid_url
    coordinator.inventory_data["CAM001"].pop("last_alarm_time", None)
    coordinator.merge_mqtt_update(
        "CAM001", {"ext": {"channel_type": 1, "channel_no": 2, "image": malformed_url}}
    )
    channel = camera_channels(coordinator.data["CAM001"])[1]
    target = camera.EzvizChannelCamera(hass, coordinator, "CAM001", channel)
    body = jpeg("blue")
    payload = (
        b"mutichhikpic\x81\xfe"
        + pack(">HHII", 2, 0xCAFE, 4 + len(body), len(body))
        + body
    )

    async def get(url: str, **_kwargs: object) -> httpx.Response:
        request = httpx.Request("GET", url)
        assert url == valid_url
        return httpx.Response(200, content=payload, request=request)

    mock_get = AsyncMock(side_effect=get)
    monkeypatch.setattr(
        image, "get_async_client", lambda _hass: SimpleNamespace(get=mock_get)
    )
    try:
        assert await target.async_camera_image() == body
        assert [call.args[0] for call in mock_get.await_args_list] == [
            malformed_url,
            valid_url,
        ]
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize("multi_lens", [False, True])
async def test_stills_only_shows_alarm_images_on_original_camera(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, multi_lens: bool
) -> None:
    """The original camera serves only verified stills without starting RTSP."""
    coordinator, _, sent = dual(hass, monkeypatch)
    if not multi_lens:
        coordinator.data["CAM001"]["resourceInfos"].pop()
    coordinator.inventory_data["CAM001"].pop("last_alarm_pic", None)
    entry = coordinator.config_entry
    hass.config_entries.async_update_entry(
        entry, options={"cameras": {"CAM001": {"rtsp_stream_path": None}}}
    )
    ffmpeg_image = AsyncMock()
    monkeypatch.setattr(camera.ffmpeg, "async_get_image", ffmpeg_image)
    first, second = jpeg("red"), jpeg("blue")

    async def get(url: str, **_kwargs: object) -> httpx.Response:
        request = httpx.Request("GET", url)
        body = first if request.url.path == "/first" else second
        return httpx.Response(200, content=body, request=request)

    monkeypatch.setattr(
        image, "get_async_client", lambda _hass: SimpleNamespace(get=get)
    )

    def push(channel: int, path: str | None = None) -> None:
        ext = {"channel_type": 1, "channel_no": channel, "msgId": f"{channel}-{path}"}
        if path is not None:
            ext["image"] = f"https://images.example.invalid/{path}"
        coordinator.merge_mqtt_update("CAM001", {"ext": ext})

    added: list[camera.EzvizCamera] = []
    try:
        await camera.async_setup_entry(hass, entry, added.extend)
        primary = added[0]
        assert primary.unique_id == "CAM001"
        assert not primary.supported_features
        assert not await primary.stream_source()
        assert await primary.async_create_stream() is None
        assert await primary.async_camera_image() is None

        if multi_lens:
            push(2, "second")
            assert await primary.async_camera_image() is None
            assert await added[1].async_camera_image() == second

        push(1, "first")
        assert await primary.async_camera_image() == first
        push(1)
        assert await primary.async_camera_image() == first
        ffmpeg_image.assert_not_awaited()
        assert not sent  # Loading the preview never calls Capture picture.
    finally:
        await coordinator.async_close()


async def test_concurrent_lens_images_share_download_and_keep_identity(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Batch SDK decoding selects channel IDs, not request/record order."""
    coordinator, _, _ = dual(hass, monkeypatch)
    channels = camera_channels(coordinator.data["CAM001"])
    first, second = jpeg("red"), jpeg("blue")
    payload = b"mutichhikpic\x81\xfe" + b"".join(
        pack(">HHII", number, 0xCAFE, 4 + len(body), len(body)) + body
        for number, body in [(2, second), (1, first)]
    )
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def get(url: str, **_kwargs: object) -> httpx.Response:
        calls.append(url)
        started.set()
        await release.wait()
        return httpx.Response(200, content=payload, request=httpx.Request("GET", url))

    monkeypatch.setattr(
        image, "get_async_client", lambda _hass: SimpleNamespace(get=get)
    )
    targets = [
        camera.EzvizChannelCamera(hass, coordinator, "CAM001", c) for c in channels
    ]
    tasks = [asyncio.create_task(t.async_camera_image()) for t in targets]
    try:
        await started.wait()
        release.set()
        assert await asyncio.gather(*tasks) == [first, second]
        assert await targets[0].async_camera_image() == first
        assert await targets[1].async_camera_image() == second
        assert len(calls) == 1
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await coordinator.async_close()


@pytest.mark.parametrize("response_kind", ["html", "truncated_jpeg", "ambiguous"])
async def test_invalid_lens_batch_retries_the_same_source(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, response_kind: str
) -> None:
    """An HTTP 200 alone does not make a response a reusable lens batch."""
    coordinator, _, _ = dual(hass, monkeypatch)
    body = jpeg("blue")
    if response_kind == "ambiguous":
        invalid = body
        valid = (
            b"mutichhikpic\x81\xfe"
            + pack(">HHII", 2, 0xCAFE, 4 + len(body), len(body))
            + body
        )
    else:
        invalid = (
            b"<html>Temporary error</html>" if response_kind == "html" else body[:40]
        )
        valid = body
    url = "https://images.example.invalid/retry"
    get = AsyncMock(
        side_effect=[
            httpx.Response(200, content=content, request=httpx.Request("GET", url))
            for content in (invalid, valid)
        ]
    )
    monkeypatch.setattr(
        image, "get_async_client", lambda _hass: SimpleNamespace(get=get)
    )
    try:
        for expected in (None, body, body):
            assert (
                await image.async_channel_image(
                    hass,
                    coordinator,
                    "CAM001",
                    "Video_1:2",
                    url,
                    None,
                    known_source=response_kind != "ambiguous",
                    generation=1,
                )
                == expected
            )
        assert get.await_count == 2
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize(
    ("push_time", "poll_hour", "polled_channel", "expected"),
    [
        ("2026-11-08 12:00:00", 13, 2, "poll"),
        ("2026-11-08 14:00:00", 13, 2, "push"),
        ("2026-11-08 12:00:00", 13, 1, "push"),
        (None, 13, 2, "poll"),
        (None, 11, 2, "push"),
        ("2026-11-08T10:00:00Z", 13, 2, "poll"),
        (1794132000000, 13, 2, "poll"),
    ],
)
async def test_lens_image_orders_poll_and_push(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    push_time: str | int | None,
    poll_hour: int,
    polled_channel: int,
    expected: str,
) -> None:
    """Newer same-lens stills win, but other lenses cannot displace a push."""
    coordinator, _, _ = dual(hass, monkeypatch)
    images = {"/old": jpeg("red"), "/push": jpeg("blue"), "/poll": jpeg("green")}
    old = {
        **coordinator.inventory_data["CAM001"],
        "cam_timezone": "Africa/Johannesburg",
        "last_alarm_pic": "https://images.example.invalid/old",
        "last_alarm_time": "2026-11-08 11:00:00",
    }
    polled = old

    def poll() -> DeviceSnapshot:
        snapshot = coordinator.inventory_snapshot
        assert snapshot is not None
        return replace(
            snapshot,
            devices={"CAM001": CameraState("CAM001", "camera", polled)},
        )

    async def get(url: str, **_kwargs: object) -> httpx.Response:
        request = httpx.Request("GET", url)
        path = request.url.path
        body = images[path]
        if path != "/push":
            channel = 2 if path == "/old" else polled_channel
            body = (
                b"mutichhikpic\x81\xfe"
                + pack(">HHII", channel, 0xCAFE, 4 + len(body), len(body))
                + body
            )
        return httpx.Response(200, content=body, request=request)

    monkeypatch.setattr(coordinator, "_poll_sync", poll)
    monkeypatch.setattr(
        image, "get_async_client", lambda _hass: SimpleNamespace(get=get)
    )

    def push(channel: int, url: str) -> None:
        coordinator.merge_mqtt_update(
            "CAM001",
            {
                "ext": {
                    "channel_type": 1,
                    "channel_no": channel,
                    "image": url,
                    "time": push_time,
                }
            },
        )

    try:
        await coordinator.async_refresh()
        channel = camera_channels(coordinator.data["CAM001"])[1]
        target = camera.EzvizChannelCamera(hass, coordinator, "CAM001", channel)
        assert await target.async_camera_image() == images["/old"]
        push(2, "https://images.example.invalid/push")
        assert await target.async_camera_image() == images["/push"]
        polled = {
            **old,
            "last_alarm_pic": "https://images.example.invalid/poll",
            "last_alarm_time": f"2026-11-08 {poll_hour}:00:00",
        }
        await coordinator.async_refresh()
        # An unrelated push updates the legacy device-wide image, not the poll.
        push(1, "https://images.example.invalid/sibling")
        assert await target.async_camera_image() == images[f"/{expected}"]
        if push_time is not None:
            # The same comparison also applies to a notification arriving late.
            push(2, "https://images.example.invalid/push")
            assert await target.async_camera_image() == images[f"/{expected}"]
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize("with_image", [True, False])
@pytest.mark.parametrize(
    ("fixture_name", "lens_count", "target_channel", "code"),
    [
        ("single_lens_motion", 1, "Video:1", 10002),
        ("multi_lens_human", 2, "Video_1:2", 10120),
    ],
)
async def test_sanitized_push_routes_to_the_explicit_lens(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    fixture_name: str,
    lens_count: int,
    target_channel: str,
    code: int,
    with_image: bool,
) -> None:
    """Replay production-shaped pushes without needing any network media."""
    fixture_path = PUSH_FIXTURES / f"{fixture_name}.json"
    envelope = json.loads(fixture_path.read_text(encoding="utf-8"))
    assert envelope["event_type"] == "ezviz_push_event"
    message = envelope["data"]
    if not with_image:
        del message["ext"]["image"]

    coordinator, _, _ = dual(hass, monkeypatch)
    channels = coordinator.data["CAM001"]["resourceInfos"][:lens_count]
    coordinator.data["CAM001"]["resourceInfos"] = channels
    entry = coordinator.config_entry
    registry = er.async_get(hass)
    legacy = (
        registry.async_get_or_create(
            "event",
            DOMAIN,
            f"CAM001_channel_{target_channel}_notification",
            config_entry=entry,
            suggested_object_id="camera_lens_2_notification",
        )
        if lens_count > 1
        else None
    )
    discovered: list[event.EzvizChannelNotification] = []
    platforms = []
    try:
        await event.async_setup_entry(hass, entry, discovered.extend)
        assert len(discovered) == lens_count
        entities = {entity.unique_id: entity for entity in discovered}
        target_entity = entities[f"CAM001_channel_{target_channel}_notification"]
        platforms = [await add(hass, entity, "event") for entity in discovered]
        if legacy is not None:
            assert target_entity.entity_id == legacy.entity_id
        coordinator.merge_mqtt_update("CAM001", message)
        await hass.async_block_till_done()
        target = hass.states.get(target_entity.entity_id)
        assert target is not None and target.state != "unknown"
        assert target.name.endswith(f"Lens {lens_count} last notification")
        assert target.attributes["event_type"] == "notification"
        assert target.attributes["code"] == code
        assert target.attributes["source_time"] == "2025-01-01 00:00:00"
        assert "images.example.invalid" not in str(target.attributes)
        assert (("CAM001", target_channel) in coordinator.channel_images) == with_image
        for entity in discovered:
            if entity is not target_entity:
                sibling = hass.states.get(entity.entity_id)
                assert sibling is not None and sibling.state == "unknown"

        coordinator.merge_mqtt_update("CAM001", message)
        unscoped = {**message["ext"], "msgId": "device-wide-notification"}
        del unscoped["channel_no"]
        coordinator.merge_mqtt_update("CAM001", {**message, "ext": unscoped})
        await hass.async_block_till_done()
        assert hass.states.get(target.entity_id) == target
    finally:
        for platform in platforms:
            await platform.async_reset()
        await coordinator.async_close()


async def test_notifications_are_channel_scoped_deduplicated_and_private(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown/no-ID messages never invent a lens event or expose signed URLs."""
    coordinator, _, _ = dual(hass, monkeypatch)
    entities = [
        event.EzvizChannelNotification(coordinator, "CAM001", c)
        for c in camera_channels(coordinator.data["CAM001"])
    ]
    platforms = [await add(hass, e, "event") for e in entities]
    received = [MagicMock(), MagicMock()]
    for entity, callback in zip(entities, received, strict=True):
        monkeypatch.setattr(entity, "_trigger_event", callback)
    message = {
        "ext": {
            "channel_type": 1,
            "channel_no": 2,
            "msgId": "synthetic-event",
            "image": "https://images.example.invalid/signed",
            "alert_type_code": 1,
        }
    }
    try:
        coordinator.merge_mqtt_update("CAM001", message)
        coordinator.merge_mqtt_update("CAM001", message)
        await hass.async_block_till_done()
        received[0].assert_not_called()
        received[1].assert_called_once_with(
            "notification", {"code": 1, "source_time": None}
        )
        assert "signed" not in str(received[1].call_args)
        assert ("CAM001", "Video_1:2") in coordinator.channel_images
        er.async_get(hass).async_update_entity(
            entities[1].entity_id, new_entity_id="event.renamed_channel"
        )
        await hass.async_block_till_done()
        coordinator.merge_mqtt_update(
            "CAM001", {"ext": {**message["ext"], "msgId": "after-rename"}}
        )
        await hass.async_block_till_done()
        assert received[1].call_count == 2
        for index in (None, 9, True):
            coordinator.merge_mqtt_update(
                "CAM001",
                {"ext": {**message["ext"], "channel_no": index, "msgId": str(index)}},
            )
        await hass.async_block_till_done()
        assert received[1].call_count == 2
        coordinator.begin_shutdown()
        coordinator.merge_mqtt_update(
            "CAM001", {"ext": {**message["ext"], "msgId": "late"}}
        )
        await hass.async_block_till_done()
        assert received[1].call_count == 2
    finally:
        for platform in platforms:
            await platform.async_reset()
        await coordinator.async_close()


async def test_delayed_push_delivers_event_without_replacing_newer_lens_image(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compare event time, not receive order, without dropping notifications."""
    coordinator, _, _ = dual(hass, monkeypatch)
    coordinator.inventory_data["CAM001"].pop("last_alarm_pic", None)
    channel = camera_channels(coordinator.data["CAM001"])[1]
    notification = event.EzvizChannelNotification(coordinator, "CAM001", channel)
    platform = await add(hass, notification, "event")
    received = MagicMock()
    monkeypatch.setattr(notification, "_trigger_event", received)
    lens = camera.EzvizChannelCamera(hass, coordinator, "CAM001", channel)
    images = {"/first": jpeg("blue"), "/delayed": jpeg("red"), "/later": jpeg("green")}

    async def get(url: str, **_kwargs: object) -> httpx.Response:
        request = httpx.Request("GET", url)
        return httpx.Response(200, content=images[request.url.path], request=request)

    monkeypatch.setattr(
        image, "get_async_client", lambda _hass: SimpleNamespace(get=get)
    )

    def push(path: str, stamp: str | int) -> None:
        coordinator.merge_mqtt_update(
            "CAM001",
            {
                "ext": {
                    "channel_type": 1,
                    "channel_no": 2,
                    "msgId": path,
                    "image": f"https://images.example.invalid{path}",
                    "time": stamp,
                    "alert_type_code": 1,
                }
            },
        )

    try:
        push("/first", "2026-11-08T12:00:00Z")
        assert await lens.async_camera_image() == images["/first"]
        push("/delayed", 1794135600000)  # 11:00 UTC
        await hass.async_block_till_done()
        assert received.call_count == 2
        assert await lens.async_camera_image() == images["/first"]
        push("/later", "2026-11-08T15:00:00+02:00")
        assert await lens.async_camera_image() == images["/later"]
    finally:
        await platform.async_reset()
        await coordinator.async_close()


async def test_discovery_keeps_stable_ids_and_does_not_duplicate_shared_entities(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """New snapshot discovery adds channels once, even after a missing channel."""
    coordinator, _, _ = dual(hass, monkeypatch)
    added = []
    async_add_channel_entities(
        coordinator,
        coordinator.config_entry,
        added.extend,
        lambda serial, channel: [
            camera.EzvizChannelCamera(hass, coordinator, serial, channel)
        ],
    )
    try:
        assert len(added) == 2
        original = coordinator.data["CAM001"]["resourceInfos"]
        coordinator.data["CAM001"]["resourceInfos"] = original[:1]
        coordinator.inventory_snapshot = replace(
            coordinator.inventory_snapshot, revision=2
        )
        coordinator.async_update_listeners()
        assert len(added) == 2 and not added[1].available
        coordinator.data["CAM001"]["resourceInfos"] = list(reversed(original))
        coordinator.inventory_snapshot = replace(
            coordinator.inventory_snapshot, revision=3
        )
        coordinator.async_update_listeners()
        assert len(added) == 2 and added[1].available
    finally:
        await coordinator.async_close()


async def test_channel_capture_shutdown_drains_worker_without_late_snapshot(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An accepted device command cannot publish after its target starts unloading."""
    coordinator, _, _ = dual(hass, monkeypatch)
    channel = camera_channels(coordinator.data["CAM001"])[1]
    target = camera.EzvizChannelCamera(hass, coordinator, "CAM001", channel)
    platform = await add(hass, target, "camera")
    started, release = Event(), Event()
    closed = MagicMock()
    dispatched = MagicMock()

    def capture(_serial: str, number: int) -> dict[str, object]:
        assert number == 2
        started.set()
        assert release.wait(5)
        return {"captureInfo": {"picUrl": "https://images.example.invalid/late"}}

    monkeypatch.setattr(coordinator.ezviz_client, "capture_picture", capture)
    monkeypatch.setattr(coordinator.ezviz_client, "close_session", closed)
    monkeypatch.setattr(camera, "async_dispatcher_send", dispatched)
    task = asyncio.create_task(target.async_capture_picture())
    try:
        assert await hass.async_add_executor_job(started.wait, 5)
        stopping = asyncio.create_task(coordinator.async_close())
        await asyncio.sleep(0)
        assert not closed.called
        release.set()
        with pytest.raises(HomeAssistantError):
            await task
        await stopping
        closed.assert_called_once()
        dispatched.assert_not_called()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await platform.async_reset()
        await coordinator.async_close()


@pytest.mark.parametrize("change", ["key", "poll"])
async def test_lens_image_does_not_publish_after_source_change(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """An in-flight image belongs to its original key and channel generation."""
    coordinator, _, _ = dual(hass, monkeypatch)
    channel = camera_channels(coordinator.data["CAM001"])[1]
    target = camera.EzvizChannelCamera(hass, coordinator, "CAM001", channel)
    started, release = asyncio.Event(), asyncio.Event()

    async def get(url: str, **_kwargs: object) -> httpx.Response:
        started.set()
        await release.wait()
        body = jpeg("blue")
        payload = (
            b"mutichhikpic\x81\xfe"
            + pack(">HHII", 2, 0xCAFE, 4 + len(body), len(body))
            + body
        )
        return httpx.Response(200, content=payload, request=httpx.Request("GET", url))

    monkeypatch.setattr(
        image, "get_async_client", lambda _hass: SimpleNamespace(get=get)
    )
    task = asyncio.create_task(target.async_camera_image())
    try:
        await started.wait()
        if change == "key":
            hass.config_entries.async_update_entry(
                coordinator.config_entry,
                options={"cameras": {"CAM001": {"enc_key": "new-key"}}},
            )
        else:
            coordinator.inventory_data["CAM001"]["last_alarm_time"] = (
                "2026-11-08 13:00:00"
            )
        release.set()
        assert await task is None
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await coordinator.async_close()


async def test_lens_options_conflict_preserves_concurrent_path_changes(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent options writes require review instead of overwriting another lens."""
    coordinator, _, _ = dual(hass, monkeypatch)
    monkeypatch.setattr(
        hass.config_entries, "async_reload", AsyncMock(return_value=True)
    )
    entry = coordinator.config_entry
    manager = hass.config_entries.options
    try:
        result = await manager.async_init(entry.entry_id)
        result = await manager.async_configure(
            result["flow_id"], {"next_step_id": "camera_select"}
        )
        result = await manager.async_configure(result["flow_id"], {"serial": "CAM001"})
        assert result["step_id"] == "camera_menu"
        result = await manager.async_configure(
            result["flow_id"], {"next_step_id": "lens_streams"}
        )
        result = await manager.async_configure(
            result["flow_id"], {"lens_1": "substream", "lens_2": "custom"}
        )
        hass.config_entries.async_update_entry(
            entry,
            options={
                "cameras": {
                    "CAM001": {CONF_LENS_RTSP_PATHS: {"Video:1": "/concurrent"}}
                }
            },
        )
        result = await manager.async_configure(result["flow_id"], {"lens_2": "/second"})
        assert result["errors"] == {"base": "options_changed"}
        assert entry.options["cameras"]["CAM001"][CONF_LENS_RTSP_PATHS] == {
            "Video:1": "/concurrent"
        }
        result = await manager.async_configure(
            result["flow_id"], {"lens_1": "substream", "lens_2": "custom"}
        )
        result = await manager.async_configure(result["flow_id"], {"lens_2": "/second"})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options["cameras"]["CAM001"][CONF_LENS_RTSP_PATHS] == {
            "Video:1": "/concurrent",
            "Video_1:2": "/second",
        }
    finally:
        await coordinator.async_close()


async def test_lens_options_keep_primary_when_no_reported_channels_remain(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A channel count alone does not invent a lens target."""
    coordinator, _, _ = dual(hass, monkeypatch)
    manager = hass.config_entries.options
    try:
        result = await manager.async_init(coordinator.config_entry.entry_id)
        result = await manager.async_configure(
            result["flow_id"], {"next_step_id": "camera_select"}
        )
        result = await manager.async_configure(result["flow_id"], {"serial": "CAM001"})
        coordinator.data["CAM001"]["resourceInfos"] = []
        coordinator.data["CAM001"]["supported_channels"] = 2
        result = await manager.async_configure(
            result["flow_id"], {"next_step_id": "lens_streams"}
        )
        assert result["data_schema"]({}) == {"lens_1": "substream"}
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize("known_camera_lens", [True, False])
async def test_only_multi_lens_registry_evidence_restores_a_remaining_camera_lens(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, known_camera_lens: bool
) -> None:
    """A saved notification alone does not establish that a camera has extra lenses."""
    coordinator, _, _ = dual(hass, monkeypatch)
    entry = coordinator.config_entry
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "event", DOMAIN, "CAM001_channel_Video_1:2_notification", config_entry=entry
    )
    if known_camera_lens:
        registry.async_get_or_create(
            "camera", DOMAIN, "CAM001_channel_Video_1:2", config_entry=entry
        )
    coordinator.data["CAM001"]["resourceInfos"] = coordinator.data["CAM001"][
        "resourceInfos"
    ][1:]
    added = []
    try:
        async_add_channel_entities(
            coordinator,
            entry,
            added.extend,
            lambda serial, channel: [
                camera.EzvizChannelCamera(hass, coordinator, serial, channel)
            ],
        )
        assert len(added) == int(known_camera_lens)
        if known_camera_lens:
            assert added[0].unique_id == "CAM001_channel_Video_1:2"
            assert added[0].available
    finally:
        await coordinator.async_close()


async def test_media_root_scans_lens_registry_once_per_entry(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the camera with registry evidence gets a surviving lens folder."""
    coordinator, _, _ = dual(hass, monkeypatch)
    entry = coordinator.config_entry
    devices = coordinator.data
    devices["CAM001"]["resourceInfos"].pop(0)
    devices["CAM002"] = {**devices["CAM001"], "last_alarm_pic": None}
    er.async_get(hass).async_get_or_create(
        "camera", DOMAIN, "CAM001_channel_Video_1:2", config_entry=entry
    )
    monkeypatch.setattr(
        hass.config_entries, "async_loaded_entries", lambda _domain: [entry]
    )
    scan = MagicMock(wraps=er.async_entries_for_config_entry)
    monkeypatch.setattr(er, "async_entries_for_config_entry", scan)
    try:
        result = await media.EzvizMediaSource(hass).async_browse_media(
            SimpleNamespace(identifier=None)
        )
        lens_folders = [
            item.identifier
            for item in result.children
            if item.identifier.startswith("CLENS|")
        ]
        assert lens_folders == [
            f"CLENS|{entry.entry_id}|CAM001|{media._b64e('Video_1:2')}|50"
        ]
        scan.assert_called_once_with(er.async_get(hass), entry.entry_id)
    finally:
        await coordinator.async_close()


async def test_channel_media_filters_history_and_binds_the_resolved_lens(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unscoped history remains in the legacy folder; forged channel scopes fail."""
    coordinator, _, _ = dual(hass, monkeypatch)
    entry = coordinator.config_entry
    url = "https://images.example.invalid/history"
    alarms = [
        {"deviceSerial": "CAM001", "channel": number, "picUrl": url}
        for number in (1, 2, None)
    ]
    monkeypatch.setattr(
        coordinator.ezviz_client,
        "get_alarminfo",
        MagicMock(return_value={"alarms": alarms}),
    )
    source = media.EzvizMediaSource(hass)
    identifier = f"CLENS|{entry.entry_id}|CAM001|{media._b64e('Video_1:2')}|50"
    try:
        result = await source.async_browse_media(SimpleNamespace(identifier=identifier))
        assert result.identifier == identifier and len(result.children) == 1
        item = result.children[0]
        assert "Lens 2" in item.title
        resolved = await source.async_resolve_media(
            SimpleNamespace(identifier=item.identifier)
        )
        assert resolved.url.startswith("/api/ezviz_cloud/image/")
        coordinator.register_image("CAM001", url)
        forged = item.identifier.rsplit("|", 1)[0] + "|" + media._b64e("Video:1")
        with pytest.raises(Unresolvable):
            await source.async_resolve_media(SimpleNamespace(identifier=forged))
        coordinator.data["CAM001"]["resourceInfos"] = []
        with pytest.raises(Unresolvable):
            await source.async_resolve_media(
                SimpleNamespace(identifier=item.identifier)
            )
    finally:
        await coordinator.async_close()


async def test_channel_proxy_uses_sdk_selection_and_keeps_authorization_private(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opaque references bind image channel selection without bypassing URL checks."""
    coordinator, _, _ = dual(hass, monkeypatch)
    entry = coordinator.config_entry
    first, second = jpeg("red"), jpeg("blue")
    payload = b"mutichhikpic\x81\xfe" + b"".join(
        pack(">HHII", number, 0xCAFE, 4 + len(body), len(body)) + body
        for number, body in [(1, first), (2, second)]
    )
    response = SimpleNamespace(
        status=200,
        content_type="image/jpeg",
        read=AsyncMock(return_value=payload),
        release=MagicMock(),
    )
    session = SimpleNamespace(get=AsyncMock(return_value=response), close=AsyncMock())
    monkeypatch.setattr(views, "ClientSession", lambda **_kwargs: session)
    proxy = views.ImageProxyView(hass)
    try:
        reference = coordinator.register_image(
            "CAM001", "https://images.example.invalid/channel", "Video_1:2"
        )
        result = await proxy.get(
            SimpleNamespace(headers={"Authorization": "PRIVATE"}),
            entry.entry_id,
            "CAM001",
            reference,
        )
        assert result.status == 200 and result.body == second
        assert "Authorization" not in session.get.call_args.kwargs["headers"]
        private = coordinator.register_image(
            "CAM001", "http://127.0.0.1/private", "Video_1:2"
        )
        assert (
            await proxy.get(SimpleNamespace(), entry.entry_id, "CAM001", private)
        ).status == 400
        coordinator.data["CAM001"]["resourceInfos"] = []
        assert (
            await proxy.get(SimpleNamespace(), entry.entry_id, "CAM001", reference)
        ).status == 404
        assert session.get.await_count == 1
        coordinator.data["CAM001"]["resourceInfos"] = [
            {"resourceIdentifier": "Video_1", "localIndex": "2"}
        ]

        async def removed_during_fetch() -> bytes:
            coordinator.data.pop("CAM001")
            return payload

        response.read.side_effect = removed_during_fetch
        result = await proxy.get(SimpleNamespace(), entry.entry_id, "CAM001", reference)
        assert result.status == 400 and result.body != second
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize("path", ["/verified/lens2", ""])
async def test_lens_options_use_native_reload_and_preserve_other_camera_options(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """The form stores only a path and does not fetch credentials or probe RTSP."""
    coordinator, _, _ = dual(hass, monkeypatch)
    reload_entry = AsyncMock(return_value=True)
    monkeypatch.setattr(hass.config_entries, "async_reload", reload_entry)
    entry = coordinator.config_entry
    hass.config_entries.async_update_entry(
        entry,
        options={
            "timeout": 41,
            "cameras": {
                "CAM001": {
                    "enc_key": "keep",
                    "rtsp_stream_path": "/legacy",
                    "unknown": 7,
                    CONF_LENS_RTSP_PATHS: {"Video:1": "/lens1", "Video_1:2": "/old"},
                }
            },
        },
    )
    manager = hass.config_entries.options
    try:
        result = await manager.async_init(entry.entry_id)
        result = await manager.async_configure(
            result["flow_id"], {"next_step_id": "camera_select"}
        )
        result = await manager.async_configure(result["flow_id"], {"serial": "CAM001"})
        assert result["step_id"] == "camera_menu"
        result = await manager.async_configure(
            result["flow_id"], {"next_step_id": "lens_streams"}
        )
        result = await manager.async_configure(
            result["flow_id"],
            {"lens_1": "custom", "lens_2": "custom" if path else "stills"},
        )
        assert result["step_id"] == "lens_stream_edit"
        assert result["data_schema"]({})["lens_1"] == "/legacy"
        if path:
            result = await manager.async_configure(
                result["flow_id"], {"lens_2": "rtsp://private.invalid/credentials"}
            )
            assert result["errors"] == {"lens_2": "invalid_rtsp_path"}
        result = await manager.async_configure(
            result["flow_id"], {"lens_2": path} if path else {}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        options = entry.options["cameras"]["CAM001"]
        assert options["enc_key"] == "keep" and options["unknown"] == 7
        assert options["rtsp_stream_path"] == "/legacy"
        assert options[CONF_LENS_RTSP_PATHS].get("Video_1:2", "") == path
        assert options[CONF_LENS_RTSP_PATHS]["Video:1"] == "/lens1"
        reload_entry.assert_awaited_once_with(entry.entry_id)
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize(
    ("mode", "suffix"),
    [("main_stream", "101"), ("substream", "102"), ("custom", "103"), ("stills", "")],
)
async def test_h9c_lens_substreams_default_and_can_be_overridden(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, mode: str, suffix: str
) -> None:
    """H9c uses the independent low-bandwidth routes without editing the original."""
    coordinator, legacy, _ = dual(hass, monkeypatch)
    coordinator.data["CAM001"]["device_sub_category"] = "CS-H9c-R100"
    monkeypatch.setattr(
        hass.config_entries, "async_reload", AsyncMock(return_value=True)
    )
    entry = coordinator.config_entry
    manager = hass.config_entries.options
    hass.config_entries.async_update_entry(
        entry,
        options={
            "cameras": {
                "CAM001": {"enc_key": "synthetic", "rtsp_stream_path": "/legacy"}
            }
        },
    )
    lenses = [
        camera.EzvizChannelCamera(hass, coordinator, "CAM001", channel)
        for channel in camera_channels(coordinator.data["CAM001"])
    ]
    try:
        original = await legacy.stream_source()
        for lens, default_suffix in zip(lenses, ("102", "202"), strict=True):
            assert (await lens.stream_source()).endswith(
                f"/Streaming/Channels/{default_suffix}"
            )
        shared = await manager.async_init(entry.entry_id)
        shared = await manager.async_configure(
            shared["flow_id"], {"next_step_id": "camera_select"}
        )
        shared = await manager.async_configure(shared["flow_id"], {"serial": "CAM001"})
        shared = await manager.async_configure(
            shared["flow_id"], {"next_step_id": "camera_edit"}
        )
        assert not any(
            key.schema == "rtsp_stream_path" for key in shared["data_schema"].schema
        )
        manager.async_abort(shared["flow_id"])

        result = await manager.async_init(entry.entry_id)
        result = await manager.async_configure(
            result["flow_id"], {"next_step_id": "camera_select"}
        )
        result = await manager.async_configure(result["flow_id"], {"serial": "CAM001"})
        result = await manager.async_configure(
            result["flow_id"], {"next_step_id": "lens_streams"}
        )
        assert result["data_schema"]({}) == {
            "lens_1": "custom",
            "lens_2": "substream",
        }
        result = await manager.async_configure(
            result["flow_id"], {"lens_1": mode, "lens_2": "stills"}
        )
        if mode == "custom":
            assert result["step_id"] == "lens_stream_edit"
            assert result["data_schema"]({}) == {"lens_1": "/legacy"}
            result = await manager.async_configure(
                result["flow_id"], {"lens_1": "/Streaming/Channels/103"}
            )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert not await lenses[1].stream_source()
        assert original.endswith("/legacy")
        if suffix:
            assert (await legacy.stream_source()).endswith(
                f"/Streaming/Channels/{suffix}"
            )
        else:
            assert not await legacy.stream_source()
            assert not legacy.supported_features & CameraEntityFeature.STREAM
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize("multi_lens", [False, True])
async def test_camera_setup_reuses_original_for_first_lens(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, multi_lens: bool
) -> None:
    """Publish the original camera plus only additional lens cameras."""
    coordinator, _, _ = dual(hass, monkeypatch)
    if not multi_lens:
        coordinator.data["CAM001"]["resourceInfos"].pop()
    entry = coordinator.config_entry
    hass.config_entries.async_update_entry(
        entry, options={"cameras": {"CAM001": {"rtsp_stream_path": "/keep-original"}}}
    )
    added: list[camera.EzvizCamera] = []
    try:
        await camera.async_setup_entry(hass, entry, added.extend)
        expected = ["CAM001", "CAM001_channel_Video_1:2"] if multi_lens else ["CAM001"]
        assert [entity.unique_id for entity in added] == expected
        assert (await added[0].stream_source()).endswith("/keep-original")
    finally:
        await coordinator.async_close()


def _record_switch_requests(
    monkeypatch: pytest.MonkeyPatch,
    coordinator: EzvizDataUpdateCoordinator,
    sent: list[requests.PreparedRequest],
) -> None:
    """Keep switch tests on the real serializer without network access."""

    def send(request: requests.PreparedRequest, **kwargs: object) -> requests.Response:
        sent.append(request)
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"meta":{"code":200}}'
        return response

    monkeypatch.setattr(coordinator.ezviz_client._session, "send", send)


@pytest.mark.parametrize(
    ("legacy_flag", "flash_flag", "mode"),
    [
        ("1", "0", light.ColorMode.BRIGHTNESS),
        ("1", "1", light.ColorMode.BRIGHTNESS),
        ("0", "1", light.ColorMode.ONOFF),
    ],
)
async def test_device_wide_alarm_light(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    legacy_flag: str,
    flash_flag: str,
    mode: light.ColorMode,
) -> None:
    """Both supported routes expose at most one light with the stable identity."""
    coordinator, _, sent = dual(hass, monkeypatch)
    _record_switch_requests(monkeypatch, coordinator, sent)
    entry = coordinator.config_entry
    data = coordinator.data["CAM001"]
    data["supportExt"].update({"113": legacy_flag, "496": flash_flag, "719": "1-2"})
    if legacy_flag == "0":
        del data["supportExt"]["113"]
    data["alarm_light_luminance"] = 50
    data["SWITCH"] = [
        {"type": 303, "channelNo": 0, "enable": False},
        {"type": 303, "channelNo": 1, "enable": True},
        {"type": 303, "channelNo": 2, "enable": True},
    ]
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "light", DOMAIN, "CAM001_Light", config_entry=entry
    )
    added: list[light.EzvizLight] = []
    try:
        await light.async_setup_entry(hass, entry, added.extend)
        (shared,) = added
        assert shared.unique_id == old.unique_id
        assert shared.supported_color_modes == {mode}
        assert shared.color_mode == mode
        assert (shared.brightness is None) is (mode == light.ColorMode.ONOFF)
        assert shared.is_on is False
        assert registry.async_get(old.entity_id) is old
        if mode == light.ColorMode.ONOFF:
            await shared.async_turn_on(brightness=100)
        else:
            await shared.async_turn_on()
        await shared.async_turn_off()
        assert [request.url.rsplit("/CAM001/", 1)[1] for request in sent] == [
            "0/1/303/switchStatus",
            "0/0/303/switchStatus",
        ]
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize(
    ("support_ext", "channel_no"),
    [
        ({}, 0),
        ({}, 1),
        ({"719": "1-2"}, 0),
        ({"496": "0", "719": "1-2"}, 0),
        ({"496": "1"}, 0),
        ({"496": "1", "719": "1"}, 0),
        ({"496": "1", "719": "1-1"}, 0),
        ({"496": "1", "719": "1-two"}, 0),
    ],
)
async def test_alarm_light_requires_supported_control(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    support_ext: dict[str, str],
    channel_no: int,
) -> None:
    """Telemetry alone or a flash-only lens cannot enable channel-zero control."""
    coordinator, _, _ = dual(hass, monkeypatch)
    data = coordinator.data["CAM001"]
    data["supportExt"] = support_ext
    data["SWITCH"] = [{"type": 303, "channelNo": channel_no, "enable": False}]
    added: list[light.EzvizLight] = []
    try:
        await light.async_setup_entry(hass, coordinator.config_entry, added.extend)
        assert not added
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize("initial_camera", [False, True])
async def test_inventory_poll_discovers_alarm_light_and_sd_status(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, initial_camera: bool
) -> None:
    """Late capabilities add stable native entities; scoped state stays unknown."""
    coordinator, _, sent = dual(hass, monkeypatch)
    _record_switch_requests(monkeypatch, coordinator, sent)
    entry = coordinator.config_entry
    serial = "CAM001"
    row = dict(coordinator.data[serial])
    snapshot = coordinator.inventory_snapshot
    assert snapshot is not None
    current = replace(snapshot, devices=snapshot.devices if initial_camera else {})
    monkeypatch.setattr(coordinator, "_poll_sync", lambda: current)
    platforms = {}
    registry = er.async_get(hass)

    try:
        await coordinator.async_refresh()
        for domain, component in (("light", light), ("sensor", sensor)):
            platform = EntityPlatform(
                hass=hass,
                logger=logging.getLogger(__name__),
                domain=domain,
                platform_name=DOMAIN,
                platform=None,
                scan_interval=timedelta(seconds=30),
                entity_namespace=None,
            )
            platform.config_entry = entry
            await platform.platform_data.async_load_translations()
            platforms[domain] = platform
            await component.async_setup_entry(
                hass, entry, platform._async_schedule_add_entities_for_entry
            )
        await hass.async_block_till_done()
        assert registry.async_get_entity_id("light", DOMAIN, "CAM001_Light") is None
        assert (
            registry.async_get_entity_id("sensor", DOMAIN, "CAM001_sd_card_status")
            is None
        )

        row.update(
            supportExt={"496": "1", "719": "1-2", "4": "1"},
            SWITCH=[{"type": 303, "channelNo": 1, "enable": True}],
            STATUS={"diskNum": 1, "diskState": "-1"},
        )
        current = replace(
            snapshot,
            revision=snapshot.revision + 1,
            devices={serial: CameraState(serial, "camera", row)},
        )
        await coordinator.async_refresh()
        await hass.async_block_till_done()

        light_id = registry.async_get_entity_id("light", DOMAIN, "CAM001_Light")
        sd_id = registry.async_get_entity_id("sensor", DOMAIN, "CAM001_sd_card_status")
        assert light_id is not None
        assert sd_id is not None
        light_entity = platforms["light"].entities[light_id]
        assert isinstance(light_entity, light.EzvizLight)
        assert hass.states.get(light_id).state == "unknown"
        assert hass.states.get(sd_id).state == "unavailable"
        assert coordinator.camera_alarm_lights[serial] is None

        await light_entity.async_turn_on()
        await light_entity.async_turn_off()
        assert [request.url.rsplit("/CAM001/", 1)[1] for request in sent] == [
            "0/1/303/switchStatus",
            "0/0/303/switchStatus",
        ]
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(light_id).state == "unknown"

        row.update(
            SWITCH=[{"type": 303, "channelNo": 0, "enable": True}],
            STATUS={"diskNum": 1, "diskState": "0---------------"},
        )
        current = replace(
            current,
            revision=current.revision + 1,
            devices={serial: CameraState(serial, "camera", row)},
        )
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(light_id).state == "on"
        assert hass.states.get(sd_id).state == "normal"
        assert list(platforms["light"].entities) == [light_id]
        assert platforms["light"].entities[light_id] is light_entity
        brightness_write = MagicMock(return_value=True)
        monkeypatch.setattr(
            coordinator.ezviz_client, "set_floodlight_brightness", brightness_write
        )
        for flag, mode in (
            ("1", light.ColorMode.BRIGHTNESS),
            ("0", light.ColorMode.ONOFF),
        ):
            row["supportExt"] = {**row["supportExt"], "113": flag}
            current = replace(
                current,
                revision=current.revision + 1,
                devices={serial: CameraState(serial, "camera", row)},
            )
            await coordinator.async_refresh()
            await hass.async_block_till_done()
            assert (
                registry.async_get_entity_id("light", DOMAIN, "CAM001_Light")
                == light_id
            )
            assert platforms["light"].entities == {light_id: light_entity}
            assert light_entity.supported_color_modes == {mode}
            assert hass.states.get(light_id).attributes["supported_color_modes"] == [
                mode
            ]
            await light_entity.async_turn_on(brightness=128)
            if flag == "1":
                brightness_write.assert_called_once_with(serial, 50)
            else:
                assert brightness_write.call_count == 1
            assert sent[-1].url.endswith("/0/1/303/switchStatus")

        sent.clear()
        brightness_write.reset_mock()
        onoff = light.ColorMode.ONOFF
        brightness = light.ColorMode.BRIGHTNESS
        for flags, expected_state, mode in (
            ({"496": "1", "719": None}, "on", onoff),
            ({"496": "1", "719": "1"}, "unavailable", onoff),
            ({"496": "1", "719": None}, "unavailable", onoff),
            ({"496": "1"}, "on", onoff),
            ({"496": "1", "719": "0"}, "unavailable", onoff),
            ({"496": "1", "719": None}, "unavailable", onoff),
            ({"496": "1"}, "on", onoff),
            ({"113": "1", "496": "1", "719": "0"}, "on", brightness),
            ({"113": "0", "496": "1"}, "on", onoff),
            ({"113": "0"}, "on", onoff),
            ({"496": "0"}, "unavailable", onoff),
            ({}, "unavailable", onoff),
            ({"113": "0", "496": "1"}, "on", onoff),
            ({"113": "0", "496": "0"}, "unavailable", onoff),
            ({"113": "1", "496": "0"}, "on", brightness),
            ({"496": "0"}, "on", brightness),
            ({"113": "0"}, "unavailable", brightness),
            ({"113": "1"}, "on", brightness),
            ({"113": "0", "496": "1"}, "on", onoff),
            ({"113": "1", "496": "0"}, "on", brightness),
            ({"113": "0", "496": "1"}, "on", onoff),
        ):
            row["supportExt"] = {
                key: value
                for key, value in {"719": "1-2", **flags}.items()
                if value is not None
            }
            current = replace(
                current,
                revision=current.revision + 1,
                devices={serial: CameraState(serial, "camera", row)},
            )
            await coordinator.async_refresh()
            await hass.async_block_till_done()
            assert (
                registry.async_get_entity_id("light", DOMAIN, "CAM001_Light")
                == light_id
            )
            assert platforms["light"].entities == {light_id: light_entity}
            assert hass.states.get(light_id).state == expected_state
            assert light_entity.supported_color_modes == {mode}
            if expected_state == "unavailable":
                with pytest.raises(
                    HomeAssistantError, match="Alarm light is unavailable"
                ):
                    await light_entity.async_turn_on(brightness=128)
                with pytest.raises(
                    HomeAssistantError, match="Alarm light is unavailable"
                ):
                    await light_entity.async_turn_off()
                assert not sent

        await light_entity.async_turn_off()
        assert [request.url.rsplit("/CAM001/", 1)[1] for request in sent] == [
            "0/0/303/switchStatus",
        ]
        brightness_write.assert_not_called()

    finally:
        for platform in platforms.values():
            await platform.async_reset()
        await coordinator.async_close()


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ({"diskNum": 0, "diskState": "----------------"}, "no_card"),
        ({"diskNum": 1, "diskState": "0---------------"}, "normal"),
        ({"diskNum": 1, "diskState": "2---------------"}, "other"),
        ({"diskNum": 1, "diskState": "-1"}, None),
        ({"diskNum": 0, "diskState": "0---------------"}, None),
        ({}, None),
    ],
)
async def test_sd_card_status(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    status: dict[str, int | str],
    expected: str | None,
) -> None:
    """Read only the current device observation, including a known empty slot."""
    coordinator, _, _ = dual(hass, monkeypatch)
    coordinator.data["CAM001"].update(supportExt={"4": "1"}, STATUS=status)
    desc = next(item for item in sensor.SENSORS if item.key == "sd_card_status")
    assert sensor._is_desc_supported(coordinator.data["CAM001"], desc)
    entity = sensor.EzvizSensor(coordinator, "CAM001", desc)
    assert entity.native_value == expected
    assert entity.available is (expected is not None)
    await coordinator.async_close()


@pytest.mark.parametrize(
    ("model", "category", "flags", "share_type", "expected"),
    [
        (
            "IPC",
            "IPC",
            {"48": "1", "96": "2", "297": "1"},
            1,
            {"LIGHT", "INFRARED_LIGHT", "LIGHT_FLICKER", "ALARM_LIGHT_RELEVANCE"},
        ),
        ("IPC", "IPC", {"48": "0", "96": "1", "297": "2"}, 0, {"LIGHT"}),
        ("IPC", "IPC", {"96": "2", "297": "3"}, 2, {"LIGHT"}),
        ("DB2C", "IPC", {"242": "0"}, 0, set()),
        ("Doorbell 2 Pro", "IPC", {"242": "1"}, 0, {"LIGHT"}),
        ("W1", "IGateWay", {}, 0, {"LIGHT", "WIFI_LIGHT"}),
        ("W3", "IGateWay", {}, 0, {"LIGHT", "WIFI_LIGHT"}),
        ("CS-W3C-R100", "IGateWay", {}, 0, {"LIGHT", "WIFI_LIGHT"}),
        ("Other", "IGateWay", {}, 0, {"LIGHT"}),
    ],
)
async def test_camera_light_switch_discovery(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    category: str,
    flags: dict[str, str],
    share_type: int,
    expected: set[str],
) -> None:
    """Use the app capability gates even when every switch row is present."""
    coordinator, _, _ = dual(hass, monkeypatch)
    coordinator.data["CAM001"].update(
        device_sub_category=model,
        device_category=category,
        supportExt=flags,
        switches={3: False, 10: False, 13: False, 301: False, 305: False},
        resourceInfos=[{"shareType": share_type}],
        deviceInfos={"deviceType": model} if model.startswith("CS-") else {},
    )
    added: list[Entity] = []
    try:
        await switch.async_setup_entry(hass, coordinator.config_entry, added.extend)
        light_ids = {
            f"CAM001_{key}"
            for key in (
                "LIGHT",
                "INFRARED_LIGHT",
                "LIGHT_FLICKER",
                "ALARM_LIGHT_RELEVANCE",
                "WIFI_LIGHT",
            )
        }
        assert {entity.unique_id for entity in added} & light_ids == {
            f"CAM001_{key}" for key in expected
        }
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize(
    ("key", "switch_id", "channel", "category", "model"),
    [
        ("LIGHT", 3, 1, "IPC", "H9c"),
        ("INFRARED_LIGHT", 10, 1, "IPC", "H9c"),
        ("LIGHT_FLICKER", 301, 1, "IPC", "H9c"),
        ("PRIVACY", 7, 1, "IPC", "H9c"),
        ("ALARM_LIGHT_RELEVANCE", 305, 1, "IPC", "H9c"),
        ("WIFI_LIGHT", 13, 1, "IGateWay", "W3"),
    ],
)
async def test_camera_switch_observes_its_write_channel(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    switch_id: int,
    channel: int,
    category: str,
    model: str,
) -> None:
    """Keep read and write channels aligned without using sibling observations."""
    coordinator, _, sent = dual(hass, monkeypatch)
    _record_switch_requests(monkeypatch, coordinator, sent)
    data = coordinator.data["CAM001"]
    target = {"type": switch_id, "channelNo": channel, "enable": False}
    other = {"type": switch_id, "channelNo": 1 - channel, "enable": True}
    sibling = {"type": switch_id, "channelNo": 2, "enable": True}
    data.update(
        device_category=category,
        device_sub_category=model,
        supportExt={"40": "1", "48": "1", "96": "2", "297": "1"},
        switches={switch_id: True},
        SWITCH=[target, other, sibling],
    )
    data["resourceInfos"].reverse()
    current = coordinator.inventory_snapshot
    assert current is not None
    monkeypatch.setattr(coordinator, "_poll_sync", lambda: current)

    async def poll() -> None:
        nonlocal current
        current = replace(
            current,
            revision=current.revision + 1,
            devices={"CAM001": CameraState("CAM001", "camera", data)},
        )
        await coordinator.async_refresh()
        await hass.async_block_till_done()

    added: list[Entity] = []
    platform = None
    try:
        await poll()
        await switch.async_setup_entry(hass, coordinator.config_entry, added.extend)
        entity = next(item for item in added if item.unique_id == f"CAM001_{key}")
        assert isinstance(entity, switch.EzvizSwitch)
        platform = await add(hass, entity, "switch")
        assert hass.states.get(entity.entity_id).state == "off"
        await entity.async_turn_on()
        assert sent[-1].url.endswith(f"/{channel}/1/{switch_id}/switchStatus")

        data["SWITCH"] = [sibling]
        await poll()
        assert entity.is_on is None
        assert hass.states.get(entity.entity_id).state == "unavailable"
        with pytest.raises(HomeAssistantError, match="switch route is unavailable"):
            await entity.async_turn_off()
        assert len(sent) == 1

        data["SWITCH"] = [{**target, "enable": True}]
        await poll()
        assert hass.states.get(entity.entity_id).state == "on"

        if switch_id == 10:
            data["supportExt"] = {**data["supportExt"], "48": "0"}
            await poll()
            assert hass.states.get(entity.entity_id).state == "unavailable"
            with pytest.raises(HomeAssistantError, match="switch route is unavailable"):
                await entity.async_turn_off()
            assert len(sent) == 1
            data["supportExt"] = {**data["supportExt"], "48": "1"}
            await poll()
            assert hass.states.get(entity.entity_id).state == "on"

        assert platform.entities[entity.entity_id] is entity
        await entity.async_turn_off()
        assert sent[-1].url.endswith(f"/{channel}/0/{switch_id}/switchStatus")
    finally:
        if platform is not None:
            await platform.async_reset()
        await coordinator.async_close()


@pytest.mark.parametrize(("key", "switch_id"), [("LIGHT_FLICKER", 301), ("PRIVACY", 7)])
async def test_camera_switch_can_read_device_state_and_write_to_camera(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    switch_id: int,
) -> None:
    """Discover device-wide state without changing the app's write channel."""
    coordinator, _, sent = dual(hass, monkeypatch)
    _record_switch_requests(monkeypatch, coordinator, sent)
    coordinator.data["CAM001"].update(
        device_category="IPC",
        device_sub_category="H9c",
        supportExt={"40": "1", "96": "2"},
        SWITCH=[
            {"type": switch_id, "channelNo": 0, "enable": False},
            {"type": switch_id, "channelNo": 2, "enable": True},
        ],
    )
    added: list[Entity] = []
    platform = None
    try:
        await switch.async_setup_entry(hass, coordinator.config_entry, added.extend)
        entity = next(item for item in added if item.unique_id == f"CAM001_{key}")
        assert isinstance(entity, switch.EzvizSwitch)
        platform = await add(hass, entity, "switch")
        assert hass.states.get(entity.entity_id).state == "off"
        await entity.async_turn_on()
        assert sent[-1].url.endswith(f"/CAM001/1/1/{switch_id}/switchStatus")
        assert entity.is_on is False  # ACK is not an observation.
    finally:
        if platform is not None:
            await platform.async_reset()
        await coordinator.async_close()


@pytest.mark.parametrize(
    ("resources", "channel"),
    [
        ([], 0),
        ([{"resourceType": 50, "localIndex": "3"}], 3),
    ],
)
async def test_privacy_switch_uses_reported_or_legacy_channel(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    resources: list[dict[str, int | str]],
    channel: int,
) -> None:
    """A single reported channel or the legacy default survives a v3 rejection."""
    coordinator, _, sent = dual(hass, monkeypatch)
    data = coordinator.data["CAM001"]
    data.update(
        resourceInfos=resources,
        supportExt={"40": "1"},
        SWITCH=[{"type": 7, "enable": True}],
    )

    def send(request: requests.PreparedRequest, **kwargs: object) -> requests.Response:
        sent.append(request)
        response = requests.Response()
        response.status_code = 200
        response._content = (
            b'{"meta":{"code":200}}'
            if request.method == "POST"
            else b'{"meta":{"code":404}}'
        )
        return response

    monkeypatch.setattr(coordinator.ezviz_client._session, "send", send)
    added: list[Entity] = []
    try:
        await switch.async_setup_entry(hass, coordinator.config_entry, added.extend)
        entity = next(item for item in added if item.unique_id == "CAM001_PRIVACY")
        assert isinstance(entity, switch.EzvizSwitch)
        assert entity.is_on is True
        await entity.async_turn_off()

        modern, legacy = sent
        assert modern.method == "PUT"
        assert modern.url.endswith(f"/CAM001/{channel}/0/7/switchStatus")
        assert legacy.method == "POST"
        assert legacy.url.endswith("/api/device/switchStatus")
        assert legacy.body == f"serial=CAM001&enable=0&type=7&channel={channel}"
        assert entity.is_on is True  # ACK is not an observation.
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize(
    ("resource_data", "resource_id"),
    [
        ({"resourceInfos": [{"resourceId": "snapshot-id"}]}, "snapshot-id"),
        ({"resourceInfos": [], "resouceid": "projected-id"}, "projected-id"),
        ({"resourceInfos": [], "resource_id": "legacy-id"}, "legacy-id"),
        ({"resourceInfos": [{"resourceId": " "}]}, None),
    ],
)
async def test_ai_switch_uses_snapshot_without_legacy_camera_cache(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    resource_data: dict[str, object],
    resource_id: str | None,
) -> None:
    """Send both app commands through the published SDK with no cache hydration."""
    coordinator, _, sent = dual(hass, monkeypatch)
    _record_switch_requests(monkeypatch, coordinator, sent)
    coordinator.data["CAM001"].update(
        resource_data,
        supportExt={"508": "2"},
        FEATURE_INFO={
            "1": {
                "Video": {
                    "IntelligentAPP": {
                        "DownloadedAPP": {
                            "APP": [{"APPID": "app_human_detect", "enabled": False}]
                        }
                    }
                }
            }
        },
    )
    added: list[Entity] = []
    try:
        assert not coordinator.ezviz_client._cameras
        await switch.async_setup_entry(hass, coordinator.config_entry, added.extend)
        entity = next(
            item
            for item in added
            if item.unique_id == "CAM001_intelligent_app_app_human_detect"
        )
        assert isinstance(entity, switch.EzvizSwitch)
        if resource_id is None:
            with pytest.raises(HomeAssistantError, match="app resource is unavailable"):
                await entity.async_turn_on()
            assert not sent
        else:
            await entity.async_turn_on()
            await entity.async_turn_off()
            assert [request.method for request in sent] == ["PUT", "DELETE"]
            assert all(
                request.url.endswith(
                    f"/v3/intelligent-app/load/CAM001/{resource_id}/app_human_detect"
                )
                for request in sent
            )
            assert entity.is_on is False
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize(
    ("key", "switch_id", "path", "method", "payload"),
    [
        (
            "ALL_DAY_VIDEO",
            29,
            "/v3/devices/CAM001/switch?channelNo=1&enable=1&switchType=29",
            "PUT",
            None,
        ),
        (
            "HUMAN_INTELLIGENT_DETECTION",
            200,
            "/v3/faceservice/cateye/switch",
            "POST",
            "deviceSerial=CAM001&channelNo=1&enable=1&type=200",
        ),
    ],
)
@pytest.mark.parametrize("channels", [(0,), (1,), (0, 1)])
async def test_camera_switch_special_route(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    switch_id: int,
    path: str,
    method: str,
    payload: str | None,
    channels: tuple[int, ...],
) -> None:
    """Use the app write route even if only device-wide state is reported."""
    coordinator, _, sent = dual(hass, monkeypatch)
    _record_switch_requests(monkeypatch, coordinator, sent)
    coordinator.data["CAM001"].update(
        supportExt={"88": "1", "244": "1"},
        SWITCH=[
            {"type": switch_id, "channelNo": channel, "enable": index > 0}
            for index, channel in enumerate(channels)
        ],
    )
    added: list[Entity] = []
    try:
        await switch.async_setup_entry(hass, coordinator.config_entry, added.extend)
        entity = next(item for item in added if item.unique_id == f"CAM001_{key}")
        assert isinstance(entity, switch.EzvizSwitch)
        assert entity.is_on is False
        await entity.async_turn_on()
        (request,) = sent
        assert request.method == method
        assert request.url.endswith(path)
        assert request.body == payload
        assert entity.is_on is False
    finally:
        await coordinator.async_close()


async def test_osd_enables_with_inventory_only(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OSD on and off use current inventory without hydrating the SDK cache."""
    coordinator, _, sent = dual(hass, monkeypatch)
    _record_switch_requests(monkeypatch, coordinator, sent)
    coordinator.data["CAM001"].update(supportExt={"153": "1"}, name="Test Camera")
    added: list[Entity] = []
    try:
        assert not coordinator.ezviz_client._cameras
        await switch.async_setup_entry(hass, coordinator.config_entry, added.extend)
        entity = next(item for item in added if item.unique_id == "CAM001_OSD")
        assert isinstance(entity, switch.EzvizSwitch)
        await entity.async_turn_on()
        await entity.async_turn_off()
        on, off = sent
        assert on.method == off.method == "PUT"
        assert on.url == off.url
        assert on.url.endswith("/CAM001/1/osd")
        assert on.body == "osd=Test+Camera"
        assert off.body == "osd="
    finally:
        await coordinator.async_close()


async def test_replayed_push_cannot_rewind_device_alarm(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Order camera state by source time without dropping raw or distinct lens events."""
    coordinator, _, sent = dual(hass, monkeypatch)
    entry = coordinator.config_entry
    assert entry is not None
    handler = mqtt.EzvizMqttHandler(hass, coordinator.ezviz_client, entry.entry_id)
    handler._coordinator = coordinator
    lens = event.EzvizChannelNotification(
        coordinator, "CAM001", camera_channels(coordinator.data["CAM001"])[0]
    )
    platforms = [await add(hass, lens, "event")]
    registry = er.async_get(hass)
    raw: list[str] = []
    remove = hass.bus.async_listen(
        "ezviz_push_event", lambda evt: raw.append(evt.data["ext"]["msgId"])
    )
    sensors = {}
    for description in sensor.SENSORS:
        if description.key not in {"last_alarm_time", "last_alarm_type_code"}:
            continue
        entity = sensor.EzvizSensor(coordinator, "CAM001", description)
        registry.async_get_or_create(
            "sensor", DOMAIN, entity.unique_id, config_entry=entry
        )
        platforms.append(await add(hass, entity, "sensor"))
        sensors[description.key] = entity.entity_id

    async def push(identity: str, second: int, code: int) -> None:
        await hass.async_add_executor_job(
            handler._on_message,
            {
                "alert": identity,
                "ext": {
                    "device_serial": "CAM001",
                    "channel_type": 1,
                    "channel_no": 1,
                    "msgId": identity,
                    "time": f"2026-11-08T13:00:{second:02}+00:00",
                    "image": f"https://images.example.invalid/{identity}",
                    "alert_type_code": code,
                },
            },
        )
        await hass.async_block_till_done()

    try:
        await push("first", 10, 10002)
        await push("newer", 20, 10120)
        latest = hass.states.get(lens.entity_id)
        assert latest.attributes["code"] == 10120
        await push("first", 10, 10002)
        assert hass.states.get(lens.entity_id) == latest
        assert hass.states.get(sensors["last_alarm_type_code"]).state == "10120"
        await push("late", 15, 10002)
        assert hass.states.get(lens.entity_id).attributes["code"] == 10002
        assert (
            hass.states.get(sensors["last_alarm_time"]).state
            == "2026-11-08T13:00:20+00:00"
        )
        assert hass.states.get(sensors["last_alarm_type_code"]).state == "10120"
        row = coordinator.data["CAM001"]
        assert row["last_alarm_type_name"] == "newer"
        assert (
            row["last_alarm_pic"]
            == coordinator.last_motion_source("CAM001").url
            == "https://images.example.invalid/newer"
        )
        assert (
            coordinator.channel_images["CAM001", "Video:1"].url == row["last_alarm_pic"]
        )
        await push("next", 30, 10002)
        assert hass.states.get(sensors["last_alarm_type_code"]).state == "10002"
        assert raw == ["first", "newer", "first", "late", "next"]
        assert not sent
    finally:
        remove()
        for platform in platforms:
            await platform.async_reset()
        await coordinator.async_close()


@pytest.mark.parametrize(
    ("alarm", "polled_code"),
    [
        ({"msgId": "earlier", "alert_type_code": 10002}, None),
        ({"msgId": "earlier"}, None),
        ({"alert_type_code": 10002}, None),
        ({"customerInfo": {"jointChan": [2, 1]}}, 10120),
        ({}, 10120),
        ({}, None),
    ],
)
async def test_push_older_than_poll_preserves_camera_but_reaches_sibling_lens(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    alarm: dict[str, object],
    polled_code: int | None,
) -> None:
    """A newer device alarm on one lens cannot suppress another lens's image."""
    coordinator, _, _ = dual(hass, monkeypatch)
    row = coordinator.data["CAM001"]
    row.update(
        last_alarm_time="2026-11-08T12:00:00+00:00",
        last_alarm_type_code=polled_code,
        Motion_Trigger=False,
    )
    expected = row.copy()
    try:
        coordinator.merge_mqtt_update(
            "CAM001",
            {
                "ext": {
                    "channel_type": 1,
                    "channel_no": 2,
                    "time": "2026-11-08T13:59:59+02:00",
                    "image": "https://images.example.invalid/earlier",
                    **alarm,
                }
            },
        )
        assert coordinator.data["CAM001"] == expected
        assert coordinator.channel_images["CAM001", "Video_1:2"].url.endswith(
            "/earlier"
        )
    finally:
        await coordinator.async_close()


def _alarm_poll(
    coordinator: EzvizDataUpdateCoordinator,
    monkeypatch: pytest.MonkeyPatch,
    *,
    zone: str | None = None,
    stamp: str = "2026-11-08T12:00:00Z",
) -> dict[str, object]:
    """Poll an independent camera snapshot with motion cleared."""
    snapshot = coordinator.inventory_snapshot
    assert snapshot is not None
    row = {
        **coordinator.data["CAM001"],
        "cam_timezone": zone,
        "last_alarm_time": stamp,
        "last_alarm_pic": "https://images.example.invalid/poll",
        "Motion_Trigger": False,
    }
    monkeypatch.setattr(
        coordinator,
        "_poll_sync",
        lambda: replace(
            snapshot, devices={"CAM001": CameraState("CAM001", "camera", row)}
        ),
    )
    return row


@pytest.mark.parametrize(
    ("zone", "poll_time", "push_time", "accepted"),
    [
        (None, "2026-11-08 12:00:00", "2026-11-08 07:02:00", True),
        ("invalid", "2026-11-08 12:00:00", "2026-11-08 07:02:00", True),
        ("EST", "2026-11-08 12:00:00", "2026-11-08 07:02:00", True),
        (None, "2026-11-08T12:00:00Z", "2026-11-08 07:02:00", True),
        (None, "2026-11-08 12:00:00", "2026-11-08T11:59:00Z", True),
        ("America/New_York", "2026-11-08 07:00:00", "2026-11-08 06:59:00", False),
        ("UTC-05:00", "2026-11-08 07:00:00", "2026-11-08T11:59:00Z", False),
        (None, "2026-11-08T12:00:00Z", "2026-11-08T06:59:00-05:00", False),
    ],
)
async def test_poll_and_push_clock_evidence(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    zone: str | None,
    poll_time: str,
    push_time: str,
    accepted: bool,
) -> None:
    """The camera and lens must not discard a push on unrelated wall clocks."""
    coordinator, _, _ = dual(hass, monkeypatch)
    row = _alarm_poll(coordinator, monkeypatch, zone=zone, stamp=poll_time)
    try:
        await coordinator.async_refresh()
        coordinator.merge_mqtt_update(
            "CAM001",
            {
                "ext": {
                    "channel_no": 1,
                    "channel_type": 1,
                    "msgId": "new",
                    "time": push_time,
                    "image": "https://images.example.invalid/new",
                }
            },
        )
        expected = (
            "https://images.example.invalid/new" if accepted else row["last_alarm_pic"]
        )
        assert coordinator.data["CAM001"]["Motion_Trigger"] is accepted
        assert coordinator.last_motion_source("CAM001").url == expected
        assert coordinator.channel_image_sources("CAM001", "Video:1")[0][0] == expected
    finally:
        await coordinator.async_close()


async def test_channel_less_push_survives_stale_poll(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Legacy pictures still carry a timestamp, even without selection metadata."""
    coordinator, _, _ = dual(hass, monkeypatch)
    row = _alarm_poll(coordinator, monkeypatch)

    def push(key: str, stamp: str) -> None:
        coordinator.merge_mqtt_update(
            "CAM001",
            {
                "ext": {
                    "msgId": key,
                    "time": stamp,
                    "image": f"https://images.example.invalid/{key}",
                }
            },
        )

    try:
        await coordinator.async_refresh()
        push("latest", "2026-11-08T12:02:00Z")
        assert coordinator.data["CAM001"]["Motion_Trigger"] is True
        await coordinator.async_refresh()
        assert coordinator.data["CAM001"]["Motion_Trigger"] is False
        push("delayed", "2026-11-08T12:01:00Z")
        assert coordinator.data["CAM001"]["Motion_Trigger"] is False
        source = coordinator.last_motion_source("CAM001")
        assert source.url == "https://images.example.invalid/latest"
        assert source.picture is None
        assert source.source_time == datetime(2026, 11, 8, 12, 2, tzinfo=UTC)
        assert not coordinator.channel_images
        row["last_alarm_time"] = "2026-11-08T12:03:00Z"
        await coordinator.async_refresh()
        assert coordinator.last_motion_source("CAM001").url == row["last_alarm_pic"]
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize(
    ("message_id", "stamp", "trigger"),
    [
        ("first", "2026-11-08T12:02:00Z", False),
        ("first", "2026-11-08T07:02:00-05:00", False),
        ("second", "2026-11-08T12:02:00Z", True),
        ("first", "2026-11-08T12:03:00Z", True),
        (None, "2026-11-08T12:02:00Z", True),
        ("first", None, True),
    ],
)
async def test_motion_replay_after_poll(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    message_id: str | None,
    stamp: str | None,
    trigger: bool,
) -> None:
    """Suppress only duplicate motion, not raw events or equal-time enrichment."""
    coordinator, _, _ = dual(hass, monkeypatch)
    entry = coordinator.config_entry
    assert entry is not None
    _alarm_poll(coordinator, monkeypatch)
    handler = mqtt.EzvizMqttHandler(hass, coordinator.ezviz_client, entry.entry_id)
    handler._coordinator = coordinator
    raw: list[str] = []
    remove = hass.bus.async_listen(
        "ezviz_push_event", lambda evt: raw.append(evt.data["ext"]["image"])
    )
    ext = {
        "device_serial": "CAM001",
        "channel_type": 1,
        "msgId": "first",
        "time": "2026-11-08T12:02:00Z",
        "image": "https://images.example.invalid/original",
        "alert_type_code": 10002,
    }
    try:
        await coordinator.async_refresh()
        await hass.async_add_executor_job(handler._on_message, {"ext": ext})
        await hass.async_block_till_done()
        assert coordinator.data["CAM001"]["Motion_Trigger"] is True
        await coordinator.async_refresh()
        assert coordinator.data["CAM001"]["Motion_Trigger"] is False
        # First replay the exact payload, then allow a richer version.
        await hass.async_add_executor_job(handler._on_message, {"ext": ext})
        await hass.async_block_till_done()
        assert coordinator.data["CAM001"]["Motion_Trigger"] is False
        enriched = {
            **ext,
            "channel_no": 2,
            "msgId": message_id,
            "time": stamp,
            "image": "https://images.example.invalid/enriched",
            "customerInfo": {"jointChan": [2, 1]},
        }
        await hass.async_add_executor_job(handler._on_message, {"ext": enriched})
        await hass.async_block_till_done()
        assert raw == [ext["image"], ext["image"], enriched["image"]]
        assert (
            coordinator.channel_images["CAM001", "Video_1:2"].url == enriched["image"]
        )
        source = coordinator.last_motion_source("CAM001")
        assert source.url == enriched["image"]
        assert source.picture is not None and source.picture.channel == 2
        assert coordinator.data["CAM001"]["Motion_Trigger"] is trigger
    finally:
        remove()
        await coordinator.async_close()


async def test_unzoned_push_order_after_poll(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host-time poll cannot evict or override the camera's push clock."""
    coordinator, _, _ = dual(hass, monkeypatch)
    row = _alarm_poll(coordinator, monkeypatch, stamp="2026-11-08 12:00:00")

    def push(minute: int) -> None:
        coordinator.merge_mqtt_update(
            "CAM001",
            {
                "ext": {
                    "channel_no": 1,
                    "channel_type": 1,
                    "time": f"2026-11-08 07:{minute:02}:00",
                    "msgId": f"event-{minute}",
                    "image": f"https://images.example.invalid/{minute}",
                }
            },
        )

    try:
        await coordinator.async_refresh()
        push(2)
        assert coordinator.data["CAM001"]["Motion_Trigger"] is True
        await coordinator.async_refresh()
        # Reading the image after a poll must not discard the push timestamp.
        coordinator.last_motion_source("CAM001")
        push(1)
        assert coordinator.data["CAM001"]["Motion_Trigger"] is False
        assert coordinator.channel_image_sources("CAM001", "Video:1")[0][0].endswith(
            "/2"
        )
        push(3)
        assert coordinator.data["CAM001"]["Motion_Trigger"] is True
        row["last_alarm_time"] = "2026-11-08 12:05:00"
        await coordinator.async_refresh()
        assert (
            coordinator.channel_image_sources("CAM001", "Video:1")[0][0]
            == row["last_alarm_pic"]
        )
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize(
    "push_time",
    ["2026-11-08 12:02:00", "2026-11-08 07:02:00", "2026-11-08T12:02:00Z"],
)
async def test_last_motion_waits_for_poll_to_advance(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, push_time: str
) -> None:
    """An unchanged host-clock poll must not replace a pushed picture or layout."""
    coordinator, _, _ = dual(hass, monkeypatch)
    row = _alarm_poll(coordinator, monkeypatch, stamp="2026-11-08 12:00:00")
    await coordinator.async_refresh()
    target = image.EzvizLastMotion(
        hass, coordinator, "CAM001", {}, lens_index=2, lens_total=2
    )
    platform = await add(hass, target, "image")
    first, second, next_second = jpeg("red"), jpeg("blue"), jpeg("green")
    url = "https://images.example.invalid/push"
    fetch = AsyncMock(
        side_effect=[
            httpx.Response(200, content=second + first),
            httpx.Response(200, content=first + next_second),
        ]
    )
    monkeypatch.setattr(target, "_fetch_url", fetch)
    try:
        assert target.image_url == row["last_alarm_pic"]
        coordinator.merge_mqtt_update(
            "CAM001",
            {
                "ext": {
                    "channel_type": 1,
                    "channel_no": 2,
                    "msgId": "new",
                    "time": push_time,
                    "image": url,
                    "customerInfo": {"image_layout": "horizontal", "jointChan": [2, 1]},
                }
            },
        )
        assert target.image_url == url
        pushed_at = target.image_last_updated
        assert await target.async_image() == second
        for stamp in ("12:00", "11:59", "12:00"):
            row["last_alarm_time"] = f"2026-11-08 {stamp}:00"
            await coordinator.async_refresh()
            assert coordinator.data["CAM001"]["Motion_Trigger"] is False
            assert coordinator.channel_image_sources("CAM001", "Video_1:2")[0][0] == url
            assert target.image_url == url
            assert target.image_last_updated == pushed_at
            assert await target.async_image() == second
        fetch.assert_awaited_once()

        # The poll can supersede the push, even if the alarm URL is reused.
        row.update(last_alarm_time="2026-11-08 12:05:00", last_alarm_pic=url)
        await coordinator.async_refresh()
        assert target.image_last_updated == datetime(2026, 11, 8, 12, 5)
        assert await target.async_image() == next_second
        assert not coordinator.channel_image_sources("CAM001", "Video_1:2")[0][1]
        assert fetch.await_count == 2
    finally:
        await platform.async_reset()
        await coordinator.async_close()


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (None, "America/New_York"),
        ("America/New_York", None),
        ("invalid", "UTC-05:00"),
        ("UTC-05:00", "invalid"),
    ],
)
@pytest.mark.parametrize("delivery", ["replay", "older"])
async def test_camera_clock_survives_zone_change(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    before: str | None,
    after: str | None,
    delivery: str,
) -> None:
    """The same device's wall clock survives changes in poll timezone metadata."""
    coordinator, _, _ = dual(hass, monkeypatch)

    def poll_time(zone: str | None) -> str:
        # The SDK formats this same instant on a UTC host or in New York.
        return (
            "2026-11-08 12:00:00"
            if zone in (None, "invalid")
            else "2026-11-08 07:00:00"
        )

    row = _alarm_poll(coordinator, monkeypatch, zone=before, stamp=poll_time(before))
    url = "https://images.example.invalid/latest"
    ext = {
        "channel_type": 1,
        "channel_no": 1,
        "msgId": "latest",
        "image": url,
        "time": "2026-11-08 07:02:00",
        "alert_type_code": 10002,
    }
    try:
        await coordinator.async_refresh()
        coordinator.merge_mqtt_update("CAM001", {"ext": ext})
        assert coordinator.data["CAM001"]["Motion_Trigger"] is True
        row.update(cam_timezone=after, last_alarm_time=poll_time(after))
        await coordinator.async_refresh()
        assert coordinator.data["CAM001"]["Motion_Trigger"] is False

        incoming = dict(ext)
        if delivery == "older":
            incoming.update(
                msgId="older",
                time="2026-11-08 07:01:00",
                image="https://images.example.invalid/older",
            )
        coordinator.merge_mqtt_update("CAM001", {"ext": incoming})
        assert coordinator.channel_images["CAM001", "Video:1"].url == url
        assert coordinator.data["CAM001"]["Motion_Trigger"] is False
        assert coordinator.last_motion_source("CAM001").url == url
        assert coordinator.channel_image_sources("CAM001", "Video:1")[0][0] == url

        # Do not suppress a genuinely newer occurrence that reuses a message ID.
        later = {**ext, "time": "2026-11-08 07:03:00", "image": url + "-next"}
        coordinator.merge_mqtt_update("CAM001", {"ext": later})
        assert coordinator.data["CAM001"]["Motion_Trigger"] is True
        assert coordinator.last_motion_source("CAM001").url == later["image"]
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize(
    ("first", "second", "trigger"),
    [
        ("2026-11-08T07:02:00", "2026-11-08T12:02:00Z", False),
        ("2026-11-08T12:02:00Z", "2026-11-08T07:02:00", False),
        ("2026-11-01T01:30:00-04:00", "2026-11-01T01:30:00-05:00", True),
    ],
)
async def test_motion_replay_preserves_absolute_instants(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    first: str,
    second: str,
    trigger: bool,
) -> None:
    """Prefer known instants, including distinct offsets in a repeated hour."""
    coordinator, _, _ = dual(hass, monkeypatch)
    _alarm_poll(
        coordinator, monkeypatch, zone="America/New_York", stamp="2026-10-31 12:00:00"
    )
    ext = {"image": "https://images.example.invalid/image", "msgId": "same"}
    try:
        await coordinator.async_refresh()
        coordinator.merge_mqtt_update("CAM001", {"ext": {**ext, "time": first}})
        assert coordinator.data["CAM001"]["Motion_Trigger"] is True
        await coordinator.async_refresh()
        assert coordinator.data["CAM001"]["Motion_Trigger"] is False
        coordinator.merge_mqtt_update("CAM001", {"ext": {**ext, "time": second}})
        assert coordinator.data["CAM001"]["Motion_Trigger"] is trigger
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize("initial_zone", [None, "America/New_York"])
async def test_poll_resumes_after_clock_change(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    initial_zone: str | None,
) -> None:
    """Changing the SDK clock alone is not progress; the next advance still counts."""
    coordinator, _, _ = dual(hass, monkeypatch)
    row = _alarm_poll(
        coordinator,
        monkeypatch,
        zone=initial_zone,
        stamp="2026-11-08 07:00:00" if initial_zone else "2026-11-08 12:00:00",
    )
    url = "https://images.example.invalid/latest"
    try:
        await coordinator.async_refresh()
        coordinator.merge_mqtt_update(
            "CAM001",
            {
                "ext": {
                    "channel_no": 1,
                    "channel_type": 1,
                    "image": url,
                    "time": "2026-11-08 07:02:00",
                }
            },
        )
        row["cam_timezone"] = None if initial_zone else "America/New_York"
        hour = "12" if initial_zone else "07"
        for minute, expected in [("00", url), ("05", row["last_alarm_pic"])]:
            row["last_alarm_time"] = f"2026-11-08 {hour}:{minute}:00"
            await coordinator.async_refresh()
            assert coordinator.last_motion_source("CAM001").url == expected
            assert (
                coordinator.channel_image_sources("CAM001", "Video:1")[0][0] == expected
            )
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize(
    ("before", "after", "replay"),
    [
        (None, None, "exact"),
        (None, None, "renewed"),
        (None, "America/New_York", None),
        ("America/New_York", None, None),
        (None, "America/New_York", "exact"),
        ("America/New_York", None, "exact"),
    ],
)
async def test_poll_keeps_superseded_push_out_of_both_previews(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    before: str | None,
    after: str | None,
    replay: str | None,
) -> None:
    """A poll that overtook a push stays ahead across replays and clock changes."""
    coordinator, _, _ = dual(hass, monkeypatch)
    row = _alarm_poll(
        coordinator,
        monkeypatch,
        zone=before,
        stamp="2026-11-08 07:00:00" if before else "2026-11-08 12:00:00",
    )
    await coordinator.async_refresh()
    target = image.EzvizLastMotion(hass, coordinator, "CAM001", {})
    platform = await add(hass, target, "image")
    channel = camera_channels(coordinator.data["CAM001"])[0]
    lens = camera.EzvizChannelCamera(hass, coordinator, "CAM001", channel)
    url = "https://images.example.invalid"
    pushed, polled, latest = jpeg("red"), jpeg("green"), jpeg("blue")
    bodies = {"/push": pushed, "/renewed": pushed, "/poll": polled, "/next": latest}

    async def get(url: str, **_kwargs: object) -> httpx.Response:
        request = httpx.Request("GET", url)
        body = bodies[request.url.path]
        if request.url.path == "/poll":
            body = (
                b"mutichhikpic\x81\xfe"
                + pack(">HHII", 1, 0xCAFE, 4 + len(body), len(body))
                + body
            )
        return httpx.Response(200, content=body, request=request)

    monkeypatch.setattr(target, "_fetch_url", get)
    monkeypatch.setattr(
        image, "get_async_client", lambda _hass: SimpleNamespace(get=get)
    )
    hour = "07" if before or after else "12"
    ext = {
        "channel_type": 1,
        "channel_no": 1,
        "msgId": "first",
        "time": f"2026-11-08 {hour}:02:00",
        "image": f"{url}/push",
        "alert_type_code": 10002,
    }

    async def check_poll() -> None:
        assert target.image_url == row["last_alarm_pic"]
        assert await target.async_image() == polled
        assert await lens.async_camera_image() == polled
        assert coordinator.data["CAM001"]["last_alarm_time"] == row["last_alarm_time"]
        assert coordinator.data["CAM001"]["Motion_Trigger"] is False

    try:
        coordinator.merge_mqtt_update("CAM001", {"ext": ext})
        assert await target.async_image() == pushed
        assert await lens.async_camera_image() == pushed
        row["last_alarm_time"] = (
            "2026-11-08 07:03:00" if before else "2026-11-08 12:03:00"
        )
        await coordinator.async_refresh()
        await check_poll()

        if before != after:
            row.update(
                cam_timezone=after,
                last_alarm_time="2026-11-08 07:03:00"
                if after
                else "2026-11-08 12:03:00",
            )
            await coordinator.async_refresh()
        if replay:
            repeat = dict(ext)
            if replay == "renewed":
                repeat["image"] = f"{url}/renewed"
            coordinator.merge_mqtt_update("CAM001", {"ext": repeat})
        await check_poll()
        for _ in range(2):
            await coordinator.async_refresh()
            await check_poll()

        # Reusing the message ID at a later time is a new alarm.
        next_alarm = {**ext, "time": f"2026-11-08 {hour}:04:00", "image": f"{url}/next"}
        coordinator.merge_mqtt_update("CAM001", {"ext": next_alarm})
        assert coordinator.data["CAM001"]["Motion_Trigger"] is True
        assert await target.async_image() == latest
        assert await lens.async_camera_image() == latest
    finally:
        await platform.async_reset()
        await coordinator.async_close()


@pytest.mark.parametrize("channel", [None, 1])
async def test_superseded_push_before_first_image_read(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    channel: int | None,
) -> None:
    """Poll acceptance, not reading an entity, decides which image is current."""
    coordinator, _, _ = dual(hass, monkeypatch)
    row = _alarm_poll(coordinator, monkeypatch, stamp="2026-11-08 12:00:00")
    ext = {
        "msgId": "original",
        "image": "https://images.example.invalid/original",
        "time": "2026-11-08 12:02:00",
    }
    if channel is not None:
        ext["channel_no"] = channel
    try:
        await coordinator.async_refresh()
        coordinator.merge_mqtt_update("CAM001", {"ext": ext})
        row["last_alarm_time"] = "2026-11-08 12:03:00"
        await coordinator.async_refresh()
        row["cam_timezone"] = "UTC+00:00"
        await coordinator.async_refresh()
        assert coordinator.last_motion_source("CAM001").url == row["last_alarm_pic"]
        if channel is not None:
            assert not coordinator.channel_image_sources("CAM001", "Video:1")[0][1]
        row["cam_timezone"] = None
        await coordinator.async_refresh()
        coordinator.merge_mqtt_update("CAM001", {"ext": ext})
        assert coordinator.last_motion_source("CAM001").url == row["last_alarm_pic"]
        assert coordinator.data["CAM001"]["Motion_Trigger"] is False
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize(
    ("first_id", "next_id", "minute", "fresh"),
    [
        (None, None, 2, False),
        ("first", "first", 2, False),
        ("first", "other", 2, True),
        ("first", "first", 4, True),
    ],
)
async def test_poll_takeover_at_reused_image_url(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    first_id: str | None,
    next_id: str | None,
    minute: int,
    fresh: bool,
) -> None:
    """Only a fresh alarm may restore the push layout at a reused image URL."""
    coordinator, _, _ = dual(hass, monkeypatch)
    row = _alarm_poll(coordinator, monkeypatch, stamp="2026-11-08 12:00:00")

    def push(message_id: str | None, minute: int) -> None:
        coordinator.merge_mqtt_update(
            "CAM001",
            {
                "ext": {
                    "channel_no": 1,
                    "channel_type": 1,
                    "msgId": message_id,
                    "time": f"2026-11-08 12:{minute:02}:00",
                    "image": row["last_alarm_pic"],
                    "customerInfo": {"jointChan": [2, 1]},
                }
            },
        )

    try:
        await coordinator.async_refresh()
        push(first_id, 2)
        row["last_alarm_time"] = "2026-11-08 12:02:00"
        await coordinator.async_refresh()
        assert coordinator.last_motion_source("CAM001").picture is not None
        assert coordinator.channel_image_sources("CAM001", "Video:1")[0][1]

        row["last_alarm_time"] = "2026-11-08 12:03:00"
        await coordinator.async_refresh()
        assert coordinator.last_motion_source("CAM001").picture is None
        assert not coordinator.channel_image_sources("CAM001", "Video:1")[0][1]

        push(next_id, minute)
        assert (coordinator.last_motion_source("CAM001").picture is not None) is fresh
        assert coordinator.channel_image_sources("CAM001", "Video:1")[0][1] is fresh
        assert coordinator.data["CAM001"]["Motion_Trigger"] is fresh
    finally:
        await coordinator.async_close()


def _push_image_id(
    coordinator: EzvizDataUpdateCoordinator,
    message_id: str,
    *,
    serial: str = "CAM001",
    channel: int | None = 1,
    minute: int = 2,
    path: str | None = None,
) -> None:
    """Deliver one camera-local image push, independently of its download URL."""
    ext: dict[str, object] = {
        "channel_type": 1,
        "msgId": message_id,
        "time": f"2026-11-08 12:{minute:02}:00",
        "image": f"https://images.example.invalid/{path or message_id}",
        "alert_type_code": 10002,
    }
    if channel is not None:
        ext["channel_no"] = channel
    coordinator.merge_mqtt_update(serial, {"ext": ext})


@pytest.mark.parametrize(("replay", "path"), [("A", "A"), ("A", "renewed"), ("B", "B")])
async def test_same_time_image_replays_after_poll(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, replay: str, path: str
) -> None:
    """A poll replaces all earlier images at that second, not just the last ID."""
    coordinator, _, _ = dual(hass, monkeypatch)
    row = _alarm_poll(coordinator, monkeypatch, stamp="2026-11-08 12:00:00")
    await coordinator.async_refresh()
    target = image.EzvizLastMotion(hass, coordinator, "CAM001", {})
    platform = await add(hass, target, "image")
    channel = camera_channels(coordinator.data["CAM001"])[0]
    lens = camera.EzvizChannelCamera(hass, coordinator, "CAM001", channel)
    frames = {
        "A": jpeg("red"),
        "B": jpeg("blue"),
        "poll": jpeg("green"),
        "C": jpeg("yellow"),
    }

    async def get(url: str, **_kwargs: object) -> httpx.Response:
        request = httpx.Request("GET", url)
        name = request.url.path.lstrip("/")
        body = frames["A" if name == "renewed" else name]
        if name == "poll":
            body = (
                b"mutichhikpic\x81\xfe"
                + pack(">HHII", 1, 0xCAFE, 4 + len(body), len(body))
                + body
            )
        return httpx.Response(200, content=body, request=request)

    async def check(name: str) -> None:
        previews = await target.async_image(), await lens.async_camera_image()
        assert previews == (frames[name], frames[name])
        assert coordinator.data["CAM001"]["Motion_Trigger"] is (name != "poll")

    monkeypatch.setattr(target, "_fetch_url", get)
    monkeypatch.setattr(
        image, "get_async_client", lambda _hass: SimpleNamespace(get=get)
    )
    try:
        for name in ("A", "B"):
            _push_image_id(coordinator, name)
            await check(name)
        row["last_alarm_time"] = "2026-11-08 12:03:00"
        await coordinator.async_refresh()
        await check("poll")
        _push_image_id(coordinator, replay, path=path)
        await check("poll")
        for _ in range(2):
            await coordinator.async_refresh()
            await check("poll")

        # Accept an unseen ID at the same time without reviving A or B.
        _push_image_id(coordinator, "C")
        await check("C")
        for name in ("A", "B"):
            _push_image_id(coordinator, name)
            await check("C")
        _push_image_id(coordinator, "A", minute=4)
        await check("A")
    finally:
        await platform.async_reset()
        await coordinator.async_close()


@pytest.mark.parametrize("first_channel", [1, None])
async def test_same_time_image_ids_are_local(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, first_channel: int | None
) -> None:
    """An ID retired for Last Motion can be new on another lens or camera."""
    coordinator, _, _ = dual(hass, monkeypatch)
    row = _alarm_poll(coordinator, monkeypatch, stamp="2026-11-08 12:00:00")
    try:
        await coordinator.async_refresh()
        _push_image_id(coordinator, "A", channel=first_channel)
        _push_image_id(coordinator, "B")
        _push_image_id(coordinator, "other", channel=2)
        row["last_alarm_time"] = "2026-11-08 12:03:00"
        await coordinator.async_refresh()

        _push_image_id(coordinator, "A", channel=2)
        assert coordinator.channel_image_sources("CAM001", "Video_1:2")[0][0].endswith(
            "/A"
        )
        _push_image_id(coordinator, "A")
        assert coordinator.channel_image_sources("CAM001", "Video:1")[0][1] is (
            first_channel is None
        )
        assert coordinator.last_motion_source("CAM001").url == row["last_alarm_pic"]
        assert coordinator.data["CAM001"]["Motion_Trigger"] is False

        coordinator.data["CAM002"] = dict(row)
        coordinator.inventory_data["CAM002"] = dict(row)
        _push_image_id(coordinator, "A", serial="CAM002")
        assert coordinator.data["CAM002"]["last_alarm_pic"].endswith("/A")
        assert coordinator.channel_image_sources("CAM002", "Video:1")[0][1]
    finally:
        await coordinator.async_close()


async def test_same_time_image_history_bound(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the latest 64 distinct IDs per timestamp, not 64 deliveries."""
    coordinator, _, _ = dual(hass, monkeypatch)
    row = _alarm_poll(coordinator, monkeypatch, stamp="2026-11-08 12:00:00")
    try:
        await coordinator.async_refresh()
        for index in range(65):
            _push_image_id(coordinator, str(index))
        for _ in range(64):
            _push_image_id(coordinator, "64")
        row["last_alarm_time"] = "2026-11-08 12:03:00"
        await coordinator.async_refresh()
        _push_image_id(coordinator, "1")
        assert coordinator.last_motion_source("CAM001").url == row["last_alarm_pic"]
        assert not coordinator.channel_image_sources("CAM001", "Video:1")[0][1]
        _push_image_id(coordinator, "0")
        assert coordinator.data["CAM001"]["last_alarm_pic"].endswith("/0")
        assert coordinator.channel_image_sources("CAM001", "Video:1")[0][1]
    finally:
        await coordinator.async_close()


async def test_same_time_image_ids_reset_on_later_occurrence(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reusing the ID and URL later advances both clocks, even without a poll."""
    coordinator, _, _ = dual(hass, monkeypatch)
    _alarm_poll(coordinator, monkeypatch, stamp="2026-11-08 12:00:00")
    try:
        await coordinator.async_refresh()
        _push_image_id(coordinator, "A")
        first = coordinator.channel_image_sources("CAM001", "Video:1")[0]
        _push_image_id(coordinator, "A", minute=4)
        assert coordinator.channel_image_sources("CAM001", "Video:1")[0] != first
        _push_image_id(coordinator, "B", minute=3)
        assert coordinator.channel_image_sources("CAM001", "Video:1")[0][0].endswith(
            "/A"
        )
        assert coordinator.data["CAM001"]["last_alarm_time"] == "2026-11-08 12:04:00"
    finally:
        await coordinator.async_close()


async def test_same_time_image_multiple_poll_takeovers(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refreshing a current ID or changing clocks cannot drop earlier retirements."""
    coordinator, _, _ = dual(hass, monkeypatch)
    row = _alarm_poll(coordinator, monkeypatch, stamp="2026-11-08 12:00:00")
    try:
        await coordinator.async_refresh()
        for name in ("A", "B"):
            _push_image_id(coordinator, name)
        row["last_alarm_time"] = "2026-11-08 12:03:00"
        await coordinator.async_refresh()
        _push_image_id(coordinator, "C")
        _push_image_id(coordinator, "C", path="renewed")
        assert coordinator.data["CAM001"]["last_alarm_pic"].endswith("/renewed")
        assert coordinator.channel_image_sources("CAM001", "Video:1")[0][0].endswith(
            "/renewed"
        )

        row["last_alarm_time"] = "2026-11-08 12:04:00"
        await coordinator.async_refresh()
        for zone, hour in (("America/New_York", "07"), (None, "12")):
            row.update(cam_timezone=zone, last_alarm_time=f"2026-11-08 {hour}:04:00")
            await coordinator.async_refresh()
            for name in ("A", "B", "C"):
                _push_image_id(coordinator, name)
                assert (
                    coordinator.last_motion_source("CAM001").url
                    == row["last_alarm_pic"]
                )
                assert not coordinator.channel_image_sources("CAM001", "Video:1")[0][1]
                assert coordinator.data["CAM001"]["Motion_Trigger"] is False
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize(
    ("first_id", "next_id", "minute", "tagged"),
    [
        ("A", "B", 4, True),
        ("A", "A", 4, True),
        ("A", "B", 2, True),
        ("A", "A", 4, False),
        (None, None, 4, False),
    ],
)
async def test_last_motion_reused_url_refreshes_once(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    first_id: str | None,
    next_id: str | None,
    minute: int,
    tagged: bool,
) -> None:
    """New push, same URL and selection: replace the JPEG, not on repeat reads."""
    coordinator, _, _ = dual(hass, monkeypatch)
    row = _alarm_poll(coordinator, monkeypatch, stamp="2026-11-08 12:00:00")
    await coordinator.async_refresh()
    url = "https://images.example.invalid/reused"
    older, newer, sibling = jpeg("red"), jpeg("blue"), jpeg("green")

    def push(message_id: str | None, at: int) -> None:
        ext: dict[str, object] = {
            "image": url,
            "time": f"2026-11-08 12:{at:02}:00",
            "alert_type_code": 10002,
        }
        if message_id is not None:
            ext["msgId"] = message_id
        if tagged:
            ext.update(channel_type=1, channel_no=1, customerInfo={"jointChan": [2, 1]})
        coordinator.merge_mqtt_update("CAM001", {"ext": ext})

    def response(frame: bytes) -> httpx.Response:
        if tagged:
            frame = b"mutichhikpic\x81\xfe" + b"".join(
                pack(">HHII", number, 0xCAFE, 4 + len(body), len(body)) + body
                for number, body in ((2, sibling), (1, frame))
            )
        return httpx.Response(200, content=frame)

    push(first_id, 2)
    target = image.EzvizLastMotion(hass, coordinator, "CAM001", {})
    platform = await add(hass, target, "image")
    fetch = AsyncMock(side_effect=[response(older), response(newer)])
    monkeypatch.setattr(target, "_fetch_url", fetch)
    try:
        assert await target.async_image() == older
        push(first_id, 2)
        assert await target.async_image() == older
        fetch.assert_awaited_once_with(url)

        push(next_id, minute)
        assert await target.async_image() == newer
        assert await target.async_image() == newer
        push(next_id, minute)
        await coordinator.async_refresh()  # stale poll
        assert await target.async_image() == newer
        row.update(last_alarm_pic=url, last_alarm_time=f"2026-11-08 12:{minute:02}:00")
        await coordinator.async_refresh()  # confirming poll
        assert await target.async_image() == newer
        assert fetch.await_count == 2
    finally:
        await platform.async_reset()
        await coordinator.async_close()


async def test_last_motion_reused_url_fences_in_flight_download(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A late response from the previous alarm must not fill the new cache."""
    coordinator, _, _ = dual(hass, monkeypatch)
    _alarm_poll(coordinator, monkeypatch, stamp="2026-11-08 12:00:00")
    await coordinator.async_refresh()
    target = image.EzvizLastMotion(hass, coordinator, "CAM001", {})
    platform = await add(hass, target, "image")
    started, release = asyncio.Event(), asyncio.Event()
    older, newer = jpeg("red"), jpeg("blue")

    async def fetch(_url: str) -> httpx.Response:
        if not started.is_set():
            started.set()
            await release.wait()
            return httpx.Response(200, content=older)
        return httpx.Response(200, content=newer)

    download = AsyncMock(side_effect=fetch)
    monkeypatch.setattr(target, "_fetch_url", download)
    _push_image_id(coordinator, "A", path="reused")
    old = asyncio.create_task(target.async_image())
    try:
        await asyncio.wait_for(started.wait(), 3)
        _push_image_id(coordinator, "A", minute=4, path="reused")
        release.set()
        assert await old is None
        assert await asyncio.gather(target.async_image(), target.async_image()) == [
            newer,
            newer,
        ]
        assert await target.async_image() == newer
        assert download.await_count == 2
    finally:
        release.set()
        await old
        await platform.async_reset()
        await coordinator.async_close()


async def test_last_motion_reused_url_replays_across_zone_changes(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A different clock representation is not evidence of new JPEG bytes."""
    coordinator, _, _ = dual(hass, monkeypatch)
    row = _alarm_poll(coordinator, monkeypatch, stamp="2026-11-08 12:00:00")
    await coordinator.async_refresh()
    target = image.EzvizLastMotion(hass, coordinator, "CAM001", {})
    platform = await add(hass, target, "image")
    frame = jpeg("blue")
    fetch = AsyncMock(return_value=httpx.Response(200, content=frame))
    monkeypatch.setattr(target, "_fetch_url", fetch)
    try:
        _push_image_id(coordinator, "A")
        assert await target.async_image() == frame
        for zone in ("Africa/Johannesburg", None):
            row["cam_timezone"] = zone
            await coordinator.async_refresh()
            _push_image_id(coordinator, "A")
            assert await target.async_image() == frame
            assert not coordinator.data["CAM001"]["Motion_Trigger"]
        fetch.assert_awaited_once()
    finally:
        await platform.async_reset()
        await coordinator.async_close()


async def test_last_motion_reused_url_late_lens_cannot_join_old_request(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two entities' local cache generations can coincide for different alarms."""
    coordinator, _, _ = dual(hass, monkeypatch)
    _alarm_poll(coordinator, monkeypatch, stamp="2026-11-08 12:00:00")
    await coordinator.async_refresh()
    first = image.EzvizLastMotion(hass, coordinator, "CAM001", {}, lens_total=2)
    platforms = [await add(hass, first, "image")]
    started, release = asyncio.Event(), asyncio.Event()
    old_frame, new_frame = jpeg("red"), jpeg("blue")

    async def fetch(_url: str) -> httpx.Response:
        if not started.is_set():
            started.set()
            await release.wait()
            frame = old_frame
        else:
            frame = new_frame
        body = b"mutichhikpic\x81\xfe" + b"".join(
            pack(">HHII", channel, 0xCAFE, 4 + len(frame), len(frame)) + frame
            for channel in (1, 2)
        )
        return httpx.Response(200, content=body)

    monkeypatch.setattr(first, "_fetch_url", fetch)
    _push_image_id(coordinator, "A", path="reused")
    old = asyncio.create_task(first.async_image())
    try:
        await asyncio.wait_for(started.wait(), 3)
        second = image.EzvizLastMotion(
            hass, coordinator, "CAM001", {}, lens_index=2, lens_total=2
        )
        platforms.append(await add(hass, second, "image"))
        monkeypatch.setattr(second, "_fetch_url", fetch)
        _push_image_id(coordinator, "B", minute=4, path="reused")
        assert await asyncio.wait_for(second.async_image(), 3) == new_frame
        release.set()
        assert await old is None
        assert await second.async_image() == new_frame
    finally:
        release.set()
        await old
        for platform in platforms:
            await platform.async_reset()
        await coordinator.async_close()
