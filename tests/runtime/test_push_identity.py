"""Match Channel-99 device identities before any Home Assistant side effect."""

from copy import deepcopy
from unittest.mock import MagicMock

import pytest

from custom_components.ezviz_cloud import mqtt

from .test_hardening import entities
from .test_push_settings import _status


def _alarm():
    return {
        "deviceSerial": "CAM001",
        "ext": {
            "device_serial": "CAM001",
            "channel_type": 1,
            "channel_no": "1",
            "msgId": "test-event",
            "image": "https://images.example.invalid/latest",
            "time": "2026-11-08T13:00:00+00:00",
            "alert_type_code": 10002,
        },
    }


@pytest.mark.parametrize("bad", ["OTHER", None, "", " ", 1])
@pytest.mark.parametrize("location", ["outer", "alias", "status"])
async def test_conflicting_push_has_no_effect(hass, location, bad):
    """Reject the whole callback, not just the SDK's optional channel event."""
    entry, api, data, *_ = entities(hass)
    handler = mqtt.EzvizMqttHandler(hass, api, entry.entry_id)
    handler._coordinator = data
    data.data["CAM001"]["resourceInfos"] = [{"resourceIdentifier": "Video", "localIndex": "1"}]
    before = deepcopy(data.data)
    data.async_update_listeners = MagicMock()
    events = []
    hass.bus.async_listen("ezviz_push_event", lambda event: events.append(event.data))
    message = _status() if location == "status" else _alarm()
    if location == "alias":
        message["ext"]["deviceSerial"] = bad
    else:
        message["deviceSerial"] = bad
    try:
        await hass.async_add_executor_job(handler._on_message, message)
        await hass.async_block_till_done()
        assert data.data == before
        assert not data.channel_images
        assert not events
        assert data.settings._refresh_cancel is None
        data.async_update_listeners.assert_not_called()
    finally:
        await data.async_close()


@pytest.mark.parametrize("outer", [True, False])
async def test_consistent_alarm_still_updates_the_camera(hass, outer):
    """An envelope serial is optional, and unscoped alarms are still supported."""
    entry, api, data, *_ = entities(hass)
    handler = mqtt.EzvizMqttHandler(hass, api, entry.entry_id)
    handler._coordinator = data
    events = []
    hass.bus.async_listen("ezviz_push_event", lambda event: events.append(event.data))
    message = _alarm()
    message["ext"]["deviceSerial"] = "CAM001"
    if not outer:
        del message["deviceSerial"]
        del message["ext"]["channel_no"]
    try:
        await hass.async_add_executor_job(handler._on_message, message)
        await hass.async_block_till_done()
        assert data.data["CAM001"]["Motion_Trigger"] is True
        assert data.data["CAM001"]["last_alarm_pic"] == message["ext"]["image"]
        assert len(events) == 1 and events[0]["ext"] == message["ext"]
        assert "device_id" not in message
    finally:
        await data.async_close()


@pytest.mark.parametrize("mismatch", ["target", "outer", "alias"])
async def test_direct_merge_rejects_contradictory_identities(hass, mismatch):
    """An already-routed update must still agree with its destination."""
    _, _, data, *_ = entities(hass)
    before = deepcopy(data.data)
    message = _alarm()
    if mismatch == "target":
        message["deviceSerial"] = message["ext"]["device_serial"] = "OTHER"
    elif mismatch == "outer":
        message["deviceSerial"] = "OTHER"
    else:
        message["ext"]["deviceSerial"] = "OTHER"
    try:
        data.merge_mqtt_update("CAM001", message)
        assert data.data == before
    finally:
        await data.async_close()
