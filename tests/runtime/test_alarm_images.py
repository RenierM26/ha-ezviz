"""SDK 3 alarm selection with real images, HA workers and synthetic transport."""

from datetime import UTC, datetime
from io import BytesIO
import json
from pathlib import Path
from struct import pack
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

from PIL import Image
import pytest

from custom_components.ezviz_cloud import image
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


@pytest.mark.parametrize(
    ("pushed", "stale"),
    [
        ("2026-11-08T10:00:00Z", False),
        (1794132000000, False),
        ("1794132000000", True),
        ("2026-11-08 12:00:00", True),
    ],
)
async def test_local_poll_keeps_latest_layout(hass, monkeypatch, pushed, stale):
    """A local wall clock poll can confirm the push after an out-of-order poll."""
    _, _, data, _, _, second = entities(hass, lens_total=2)
    data._image_zones["CAM001"] = ZoneInfo("Africa/Johannesburg")
    one, two = jpeg("red", 16), jpeg("blue", 24)
    fetch = AsyncMock(return_value=httpx.Response(200, content=two + one))
    monkeypatch.setattr(second, "_fetch_url", fetch)

    def poll(stamp, url):
        data.data["CAM001"] = {"last_alarm_pic": url, "last_alarm_time": stamp}
        second._handle_coordinator_update()

    try:
        push(
            data, "2", time=pushed, customerInfo={"image_layout": "horizontal", "jointChan": [2, 1]}
        )
        second._handle_coordinator_update()
        url = second.image_url
        assert await second.async_image() == two
        if stale:
            poll("2026-11-08 11:59:59", "https://images.example.invalid/old")
        poll("2026-11-08 12:00:00", url)
        assert await second.async_image() == two
        assert second.image_last_updated == datetime(2026, 11, 8, 10, tzinfo=UTC)
        fetch.assert_awaited_once()
        # The same URL for a genuinely newer alarm must not inherit this order.
        poll("2026-11-08 12:01:00", url)
        assert await second.async_image() == one
        assert fetch.await_count == 2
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
