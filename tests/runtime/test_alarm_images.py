"""SDK 3 alarm selection with real images, HA workers and synthetic transport."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
import json
from pathlib import Path
from struct import pack
from unittest.mock import AsyncMock, MagicMock

from PIL import Image
from pyezvizapi.devices.snapshot import CameraState
import pytest

from custom_components.ezviz_cloud import alarm_images, image
from custom_components.ezviz_cloud.image import httpx
from homeassistant.helpers import entity_registry as er

from .test_hardening import entities


def jpeg(color, height):
    with BytesIO() as stream, Image.new("RGB", (32, height), color) as frame:
        frame.save(stream, format="JPEG")
        return stream.getvalue()


def tagged(*pictures):
    return b"mutichhikpic\x81\xfe" + b"".join(
        pack(">HHII", number, 1, 4 + len(body), len(body)) + body for number, body in pictures
    )


def push(data, channel, **ext):
    data.merge_mqtt_update(
        "CAM001",
        {
            "ext": {
                "device_serial": "CAM001",
                "channel_type": 1,
                "channel_no": channel,
                "image": "https://images.example.invalid/picture",
                "time": "2026-12-26T10:00:00+00:00",
                **ext,
            }
        },
    )


@pytest.mark.parametrize(
    "case", ["reversed", "horizontal", "conflict", "repeated", "single", "zero"]
)
async def test_last_motion_uses_same_alarm_metadata(hass, monkeypatch, case):
    """Do not flatten, recrop or substitute another lens when a channel is missing."""
    _, _, data, _, _, second = entities(hass, lens_total=2)
    first = image.EzvizLastMotion(hass, data, "CAM001", {}, lens_index=1, lens_total=2)
    first.hass = hass
    first.async_write_ha_state = MagicMock()
    one, two = jpeg("red", 16), jpeg("blue", 24)
    body, info, expected = {
        "reversed": (tagged((2, two), (1, one)), '{"jointChan":"[2,1]"}', (one, two)),
        "horizontal": (two + one, {"image_layout": "horizontal", "jointChan": [2, 1]}, (one, two)),
        "conflict": (tagged((1, one), (2, two)), {"jointChan": [2, 1]}, (None, None)),
        "repeated": (tagged((2, two), (2, one)), None, (None, two)),
        "single": (two, None, (None, two)),
        "zero": (tagged((0, two)), None, (None, None)),
    }[case]
    try:
        push(data, "2", customerInfo=info)
        for entity, wanted in zip((first, second), expected, strict=True):
            entity._handle_coordinator_update()
            fetch = AsyncMock(return_value=httpx.Response(200, content=body))
            monkeypatch.setattr(entity, "_fetch_url", fetch)
            assert await entity.async_image() == wanted
            if wanted is None:
                assert entity._cached_image is None
            else:
                assert await entity.async_image() == wanted
                fetch.assert_awaited_once()
    finally:
        await data.async_close()


async def test_same_url_cannot_reuse_another_alarm_channel(hass, monkeypatch):
    """Changing just the source channel invalidates the previous selection."""
    _, _, data, _, _, second = entities(hass, lens_total=2)
    two = jpeg("blue", 24)
    fetch = AsyncMock(return_value=httpx.Response(200, content=two))
    monkeypatch.setattr(second, "_fetch_url", fetch)
    try:
        push(data, 2)
        second._handle_coordinator_update()
        assert await second.async_image() == two
        push(data, 1)
        second._handle_coordinator_update()
        assert await second.async_image() is None
        assert second._cached_image is None
    finally:
        await data.async_close()


@pytest.mark.parametrize("order", [(2, 1), (1, 2)])
async def test_encoded_push_layout_survives_a_matching_poll(hass, monkeypatch, order):
    """The sanitized CSV field confirms [2, 1]; disagreement is never positional."""
    _, _, data, _, _, second = entities(hass, lens_total=2)
    fixture = Path(__file__).parent / "fixtures/push/multi_lens_human.json"
    message = json.loads(fixture.read_text())["data"]
    pictures = {1: jpeg("red", 16), 2: jpeg("blue", 24)}
    body = tagged(*((number, pictures[number]) for number in order))
    fetch = AsyncMock(return_value=httpx.Response(200, content=body))
    monkeypatch.setattr(second, "_fetch_url", fetch)
    try:
        data.merge_mqtt_update("CAM001", message)
        second._handle_coordinator_update()
        # SDK polling reports the same picture but omits the original push layout.
        data.data["CAM001"] = {
            "last_alarm_pic": message["ext"]["image"],
            "last_alarm_time": message["ext"]["time"],
        }
        second._handle_coordinator_update()
        expected = pictures[2] if order == (2, 1) else None
        assert await second.async_image() == expected
        fetch.assert_awaited_once()
    finally:
        await data.async_close()


async def test_reordered_views_invalidate_cache_without_changing_url(hass, monkeypatch):
    """A layout belongs to a single alarm and never to a manual capture."""
    _, _, data, _, _, second = entities(hass, lens_total=2)
    one, two = jpeg("red", 16), jpeg("blue", 24)
    fetch = AsyncMock(return_value=httpx.Response(200, content=one + two))
    monkeypatch.setattr(second, "_fetch_url", fetch)
    try:
        for order, expected in [([1, 2], two), ([2, 1], one)]:
            push(data, 2, customerInfo={"image_layout": "horizontal", "jointChan": order})
            second._handle_coordinator_update()
            assert await second.async_image() == expected
        assert fetch.await_count == 2
        capture = image.EzvizSnapshot(hass, data, "CAM001", {})
        capture.hass = hass
        capture.async_write_ha_state = MagicMock()
        capture._handle_picture_captured("https://images.example.invalid/separate")
        monkeypatch.setattr(
            capture, "_fetch_url", AsyncMock(return_value=httpx.Response(200, content=one))
        )
        assert await capture.async_image() == one
    finally:
        await data.async_close()


def camera_poll(api, data, zone):
    """Project the reported zone through the real inventory refresh, not a test override."""
    snapshot = data.inventory_snapshot
    row = {**data.data["CAM001"], "cam_timezone": zone}

    def poll(_options):
        return replace(snapshot, devices={"CAM001": CameraState("CAM001", "camera", row)})

    api.poll_devices = poll
    return row


@pytest.mark.parametrize(
    ("zone", "minutes", "pushed", "stale"),
    [
        ("Africa/Johannesburg", 120, "2026-11-08T10:00:00Z", False),
        ("Africa/Johannesburg", 120, 1794132000000, False),
        ("Africa/Johannesburg", 120, "1794132000000", True),
        ("Africa/Johannesburg", 120, "2026-11-08 12:00:00", True),
        ("UTC+02:00", 120, "2026-11-08T10:00:00Z", True),
        ("+0200", 120, "2026-11-08T10:00:00Z", False),
        (2, 120, "2026-11-08T10:00:00Z", True),
        (120, 120, 1794132000000, True),
        (7200, 120, "1794132000000", False),
        ("GMT-5", -300, "2026-11-08T10:00:00Z", False),
        ("+0545", 345, 1794132000000, True),
        (0, 0, "2026-11-08T10:00:00Z", False),
    ],
)
async def test_local_poll_keeps_latest_layout(hass, monkeypatch, zone, minutes, pushed, stale):
    """A local wall clock poll can confirm the push after an out-of-order poll."""
    _, api, data, _, _, second = entities(hass, lens_total=2)
    row = camera_poll(api, data, zone)
    local = datetime(2026, 11, 8, 10) + timedelta(minutes=minutes)
    one, two = jpeg("red", 16), jpeg("blue", 24)
    fetch = AsyncMock(return_value=httpx.Response(200, content=two + one))
    monkeypatch.setattr(second, "_fetch_url", fetch)

    async def poll(stamp, url):
        row.update(last_alarm_pic=url, last_alarm_time=stamp.isoformat(" "))
        await data.async_refresh()
        second._handle_coordinator_update()

    try:
        await data.async_refresh()
        assert ("CAM001" in data.intercom_events._zones) == (zone == "Africa/Johannesburg")
        push(
            data, "2", time=pushed, customerInfo={"image_layout": "horizontal", "jointChan": [2, 1]}
        )
        second._handle_coordinator_update()
        url = second.image_url
        assert await second.async_image() == two
        if stale:
            await poll(local - timedelta(seconds=1), "https://images.example.invalid/old")
            assert await second.async_image() == two
        await poll(local, url)
        assert await second.async_image() == two
        assert second.image_last_updated == datetime(2026, 11, 8, 10, tzinfo=UTC)
        fetch.assert_awaited_once()
        # The same URL for a genuinely newer alarm must not inherit this order.
        await poll(local + timedelta(minutes=1), url)
        assert await second.async_image() == one
        assert fetch.await_count == 2
    finally:
        await data.async_close()


@pytest.mark.parametrize(
    "zone", [True, 2.0, None, "not-a-zone", "UTC+24:00", "+0260", -1440, 86400]
)
async def test_unknown_camera_zone_does_not_assume_host_time(hass, zone):
    """An unrecognized camera offset cannot make a naive poll comparable with UTC."""
    _, api, data, _, _, _ = entities(hass)
    row = camera_poll(api, data, zone)
    row["last_alarm_time"] = "2026-11-08 12:00:00"
    try:
        await data.async_refresh()
        assert data.last_motion_source("CAM001").source_time == datetime(2026, 11, 8, 12)
        assert "CAM001" not in data.intercom_events._zones
    finally:
        await data.async_close()


@pytest.mark.parametrize("invalid", [True, 1.0])
async def test_same_url_rejects_invalid_layout_types(hass, monkeypatch, invalid):
    """A boolean or float is not an integer channel, even at the same URL/time."""
    _, _, data, _, _, second = entities(hass, lens_total=2)
    one, two = jpeg("red", 16), jpeg("blue", 24)
    monkeypatch.setattr(
        second, "_fetch_url", AsyncMock(return_value=httpx.Response(200, content=two + one))
    )
    try:
        for order, expected in [([2, 1], two), ([2, invalid], None), ([2, 1], two)]:
            push(data, "2", customerInfo={"image_layout": "horizontal", "jointChan": order})
            second._handle_coordinator_update()
            assert await second.async_image() == expected
            if expected is None:
                assert second._cached_image is None
    finally:
        await data.async_close()


@pytest.mark.parametrize("envelope", [False, True])
async def test_zero_only_last_motion_channel(hass, monkeypatch, envelope):
    """Only a sole Video:0 may stand in for the original primary."""
    _, _, data, _, _, primary = entities(hass)
    zero = {"resourceIdentifier": "Video", "localIndex": 0}
    one = {"resourceIdentifier": "Video_1", "localIndex": 1}
    body = jpeg("green", 24)
    response = tagged((0, body)) if envelope else body
    monkeypatch.setattr(
        primary, "_fetch_url", AsyncMock(return_value=httpx.Response(200, content=response))
    )
    try:
        data.data["CAM001"]["resourceInfos"] = [zero]
        push(data, "0")
        primary._handle_coordinator_update()
        assert await primary.async_image() == body
        for rows in ([zero, one], [zero]):
            # After channel 1 has been observed, even a temporary zero-only
            # inventory must not reassign a different lens to the same entity.
            data.data["CAM001"]["resourceInfos"] = rows
            primary._handle_coordinator_update()
            assert await primary.async_image() is None
    finally:
        await data.async_close()


@pytest.mark.parametrize("case", ["other", "mixed", "registered", "wrong-source"])
async def test_zero_is_not_a_primary_fallback(hass, monkeypatch, case):
    """A secondary, ambiguous or mismatched channel cannot supply the primary."""
    entry, _, data, _, _, primary = entities(hass)
    rows = [{"resourceIdentifier": "Video", "localIndex": "0"}]
    if case == "mixed":
        rows.append({"resourceIdentifier": "Video_1", "localIndex": 2})
    if case == "registered":
        er.async_get(hass).async_get_or_create(
            "camera", "ezviz_cloud", "CAM001_channel_Video:0", config_entry=entry
        )
    data.data["CAM001"]["resourceInfos"] = rows
    body = tagged((1 if case == "other" else 0, jpeg("green", 24)))
    monkeypatch.setattr(
        primary, "_fetch_url", AsyncMock(return_value=httpx.Response(200, content=body))
    )
    try:
        push(data, 1 if case == "wrong-source" else 0)
        primary._handle_coordinator_update()
        assert await primary.async_image() is None
    finally:
        await data.async_close()


@pytest.mark.parametrize("case", ["two", "four", "missing", "conflict", "short", "retry"])
async def test_concurrent_alarm_lenses_share_only_the_record_decode(hass, monkeypatch, case):
    """One overlapping batch; each entity still validates its own channel and layout."""
    total = {"four": 4, "missing": 3}.get(case, 2)
    _, _, data, *_ = entities(hass, lens_total=total)
    frames = [jpeg(color, 16) for color in ("red", "blue", "green", "yellow")[:total]]
    channels = list(range(total, 0, -1))
    if case in ("missing", "short"):
        channels.remove(1)
    layout = [1, 2] if case == "conflict" else channels
    content = tagged(*((i, frames[i - 1]) for i in channels))
    bodies = [b"mutichhikpic", content] if case == "retry" else [content]
    push(data, total, customerInfo={"jointChan": layout})
    joined = asyncio.Event()
    share = data.async_image_download
    requests = 0

    async def in_flight(key, operation):
        nonlocal requests
        requests += 1
        if requests % total == 0:
            joined.set()
        return await share(key, operation)

    async def fetch(_url):
        await asyncio.wait_for(joined.wait(), 3)
        return httpx.Response(200, content=bodies.pop(0))

    monkeypatch.setattr(data, "async_image_download", in_flight)
    download = AsyncMock(side_effect=fetch)
    decode = MagicMock(wraps=alarm_images.decode_image_records)
    monkeypatch.setattr(alarm_images, "decode_image_records", decode)
    lenses = [
        image.EzvizLastMotion(hass, data, "CAM001", {}, lens_index=i, lens_total=total)
        for i in range(1, total + 1)
    ]
    for lens in lenses:
        lens.hass = hass
        monkeypatch.setattr(lens, "_fetch_url", download)
    try:
        if case == "retry":
            assert await asyncio.gather(*(lens.async_image() for lens in lenses)) == [None] * total
            joined.clear()
        expected = [
            frame if i in channels and case not in ("conflict", "short") else None
            for i, frame in enumerate(frames, 1)
        ]
        assert await asyncio.gather(*(lens.async_image() for lens in lenses)) == expected
        for lens, frame in zip(lenses, expected, strict=True):
            if frame is not None:
                assert await lens.async_image() == frame
        assert download.await_count == (2 if case == "retry" else 1)
        assert decode.call_count == download.await_count
    finally:
        await data.async_close()


@pytest.mark.parametrize("change", ["cancel", "key", "shutdown"])
async def test_shared_alarm_decode_lifetime(hass, monkeypatch, change):
    """A cancelled viewer cannot cancel its sibling or publish after invalidation."""
    entry, _, data, *_ = entities(hass, lens_total=2)
    push(data, 2, customerInfo={"jointChan": [2, 1]})
    one, two = jpeg("red", 16), jpeg("blue", 24)
    started, release = asyncio.Event(), asyncio.Event()

    async def fetch(_url):
        started.set()
        await release.wait()
        return httpx.Response(200, content=tagged((2, two), (1, one)))

    download = AsyncMock(side_effect=fetch)
    decode = MagicMock(wraps=alarm_images.decode_image_records)
    monkeypatch.setattr(alarm_images, "decode_image_records", decode)
    viewers = []
    for i in (1, 2):
        lens = image.EzvizLastMotion(hass, data, "CAM001", {}, lens_index=i, lens_total=2)
        lens.hass = hass
        monkeypatch.setattr(lens, "_fetch_url", download)
        viewers.append(asyncio.create_task(lens.async_image()))
    try:
        await asyncio.wait_for(started.wait(), 3)
        if change == "cancel":
            viewers[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await viewers[0]
        elif change == "key":
            hass.config_entries.async_update_entry(
                entry, options={"cameras": {"CAM001": {"enc_key": "NEW"}}}
            )
        else:
            data.begin_shutdown()
        release.set()
        if change == "cancel":
            assert await viewers[1] == two
        else:
            assert await asyncio.gather(*viewers) == [None, None]
        download.assert_awaited_once()
        if change != "shutdown":
            decode.assert_called_once()
    finally:
        release.set()
        await asyncio.gather(*viewers, return_exceptions=True)
        await data.async_close()
