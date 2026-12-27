"""Alarm ordering, per-lens replay protection and Last Motion revisions."""

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import replace
from datetime import UTC, datetime
from struct import pack
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

from custom_components.ezviz_cloud import (
    alarm_images,
    camera,
    event,
    image,
    mqtt,
    sensor,
)
from custom_components.ezviz_cloud.const import DOMAIN
from custom_components.ezviz_cloud.coordinator import EzvizDataUpdateCoordinator
from custom_components.ezviz_cloud.image import httpx
from pyezvizapi import ImageRecord
from pyezvizapi.devices.channels import camera_channels
from pyezvizapi.devices.snapshot import CameraState
import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from tests.runtime.core_policy.camera_helpers import (
    add,
    dual,
    jpeg,
    setup_camera_integration,
)


@pytest.fixture(autouse=True)
def integration(hass: HomeAssistant) -> None:
    """Load EZVIZ metadata for the native entity platform."""
    setup_camera_integration(hass)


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


@pytest.mark.parametrize("message_id", [None, "same"])
async def test_last_motion_decode_is_bound_to_the_pushed_picture(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, message_id: str | None
) -> None:
    """A channel change must not reuse a sibling's decode after its HTTP request."""
    coordinator, _, _ = dual(hass, monkeypatch)
    row = _alarm_poll(coordinator, monkeypatch)
    channels = row["resourceInfos"]
    assert isinstance(channels, list)
    row["resourceInfos"] = channels[:1]
    await coordinator.async_refresh()
    first = image.EzvizLastMotion(hass, coordinator, "CAM001", {}, lens_total=2)
    second = image.EzvizLastMotion(
        hass, coordinator, "CAM001", {}, lens_index=2, lens_total=2
    )
    platforms = [await add(hass, lens, "image") for lens in (first, second)]
    url = "https://images.example.invalid/reused"
    primary, sibling = jpeg("red"), jpeg("blue")
    fetch = AsyncMock(
        side_effect=[httpx.Response(200, content=frame) for frame in (sibling, primary)]
    )
    for lens in (first, second):
        monkeypatch.setattr(lens, "_fetch_url", fetch)

    def push(channel: int) -> None:
        ext: dict[str, object] = {
            "channel_type": 1,
            "channel_no": channel,
            "image": url,
            "time": "2026-11-08T12:02:00Z",
        }
        if message_id is not None:
            ext["msgId"] = message_id
        coordinator.merge_mqtt_update("CAM001", {"ext": ext})

    decoding, release = asyncio.Event(), Event()
    decode = alarm_images.decode_image_records

    def pause_sibling(
        content: bytes, password: str | None, *, preserve_zero_channel: bool
    ) -> tuple[ImageRecord, ...]:
        if content == sibling:
            hass.loop.call_soon_threadsafe(decoding.set)
            assert release.wait(5)
        return decode(content, password, preserve_zero_channel=preserve_zero_channel)

    share = coordinator.async_image_download

    async def load_primary(
        key: tuple[object, ...],
        operation: Callable[[], Coroutine[object, object, object]],
    ) -> object:
        # Resume the old decoder only after the new request looks up its key.
        hass.loop.call_soon(release.set)
        return await share(key, operation)

    monkeypatch.setattr(alarm_images, "decode_image_records", pause_sibling)
    push(2)
    # Restoring channel 2 invalidates only its entity's channel selection.
    row["resourceInfos"] = channels
    await coordinator.async_refresh()
    pending = asyncio.create_task(second.async_image())
    try:
        await asyncio.wait_for(decoding.wait(), 3)
        fetch.assert_awaited_once_with(url)
        monkeypatch.setattr(coordinator, "async_image_download", load_primary)
        push(1)
        returned = await asyncio.wait_for(first.async_image(), 3)
        assert await pending is None
        assert second._cached_image is None
        cached = await first.async_image()
        assert returned == cached == primary
        assert first._cached_image is not None
        assert first._cached_image.content == primary
        assert fetch.await_count == 2
    finally:
        release.set()
        await pending
        for platform in platforms:
            await platform.async_reset()
        await coordinator.async_close()


@pytest.mark.parametrize("change", ["url", "layout"])
async def test_last_motion_revision_identifies_the_whole_picture(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """An exact replay can share work, but changing and restoring a picture cannot."""
    coordinator, _, _ = dual(hass, monkeypatch)

    def revision(alternate: bool) -> int:
        path = "renewed" if alternate and change == "url" else "original"
        layout = [2, 1] if alternate and change == "layout" else [1, 2]
        coordinator.merge_mqtt_update(
            "CAM001",
            {
                "ext": {
                    "channel_no": 1,
                    "image": f"https://images.example.invalid/{path}",
                    "time": "2026-11-08T12:02:00Z",
                    "customerInfo": {"jointChan": layout},
                    "msgId": "same",
                }
            },
        )
        return coordinator.last_motion_source("CAM001").revision

    try:
        original = revision(False)
        assert revision(False) == original
        changed = revision(True)
        assert changed != original
        assert revision(True) == changed
        assert revision(False) not in (original, changed)
    finally:
        await coordinator.async_close()
