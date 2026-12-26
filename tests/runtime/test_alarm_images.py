"""SDK 3 alarm selection with real images, HA workers and synthetic transport."""

from io import BytesIO
import json
from pathlib import Path
from struct import pack
from unittest.mock import AsyncMock, MagicMock

from PIL import Image
import pytest

from custom_components.ezviz_cloud import image
from custom_components.ezviz_cloud.image import httpx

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
