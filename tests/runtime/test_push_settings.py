"""Device settings use observed account data, never the alarm or write paths."""

import asyncio
from copy import deepcopy
from unittest.mock import MagicMock

import pytest

from custom_components.ezviz_cloud import mqtt, setting_writes, switch

from .test_hardening import entities
from .test_setting_writes import snapshot


def _status(**changes):
    return {
        "ext": {
            "x-type": "devStatus",
            "deviceSerial": "CAM001",
            "localIndex": "0",
            "key": "switch_1",
            "value": True,
            **changes,
        }
    }


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("switch_1", False),
        ("switch_3", True),
        ("switch_10", False),
        ("switch_22", True),
        ("switch_702", False),
        ("defence_setting", {"status": 1}),
        ("defence_setting", {"status": 0}),
    ],
)
async def test_status_requests_one_observed_refresh(hass, monkeypatch, key, value):
    """The callback requests a read, not an optimistic switch change or alarm."""
    entry, api, data, *_ = entities(hass)
    handler = mqtt.EzvizMqttHandler(hass, api, entry.entry_id)
    handler._coordinator = data
    data.merge_mqtt_update = MagicMock()
    events = []
    hass.bus.async_listen("ezviz_push_event", lambda event: events.append(event.data))
    monkeypatch.setattr(setting_writes, "REFRESH_DELAY", 0.1)
    data.data["CAM001"]["switches"] = {1: 0}
    observed = deepcopy(data.data)
    entity = switch.EzvizSwitch(
        data, "CAM001", next(desc for desc in switch.SWITCHES if desc.key == "ALARM_TONE")
    )
    api.poll_devices = MagicMock(return_value=snapshot(data, switches={1: 1}))
    try:
        event = _status(key=key, value=value, version="v3")
        await hass.async_add_executor_job(handler._on_message, event)
        await hass.async_block_till_done()
        timer = data.settings._refresh_cancel
        assert timer is not None
        handler._on_message(_status(key=key, value=value, device_serial="CAM001"))
        await hass.async_block_till_done()
        assert data.settings._refresh_cancel is timer
        assert data.data == observed
        assert entity.is_on is False
        assert not events
        data.merge_mqtt_update.assert_not_called()
        api.poll_devices.assert_not_called()
        # Only the later inventory poll supplies the new value, even on disagreement.
        async with asyncio.timeout(2):
            while not api.poll_devices.called or data.settings._refresh_task:
                await asyncio.sleep(0.005)
        api.poll_devices.assert_called_once()
        assert entity.is_on is True
    finally:
        await data.async_close()


@pytest.mark.parametrize(
    "changes",
    [
        {"deviceSerial": "OTHER"},
        {"deviceSerial": None},
        {"device_serial": "OTHER"},
        {"localIndex": "1"},
        {"localIndex": 0},
        {"key": "switch_03"},
        {"key": "switch_999"},
        {"key": []},
        {"value": 1},
        {"version": "v4"},
        {"domain": "IndicatorLight"},
        {"domain": None},
        {"key": "defence_setting", "value": {"status": True}},
        {"key": "defence_setting", "value": {"status": 2}},
        {"key": "defence_setting", "value": None},
    ],
)
async def test_bad_status_cannot_become_an_alarm(hass, changes):
    entry, api, data, *_ = entities(hass)
    handler = mqtt.EzvizMqttHandler(hass, api, entry.entry_id)
    handler._coordinator = data
    data.merge_mqtt_update = MagicMock()
    events = []
    hass.bus.async_listen("ezviz_push_event", lambda event: events.append(event.data))
    try:
        ext = {"device_serial": changes.get("deviceSerial", "CAM001"), "image": "synthetic", **changes}
        handler._on_message(_status(**ext))
        await hass.async_block_till_done()
        assert not events
        data.merge_mqtt_update.assert_not_called()
        assert data.settings._refresh_cancel is None
    finally:
        await data.async_close()


async def test_status_respects_pending_write_and_unload(hass):
    entry, api, data, *_ = entities(hass)
    handler = mqtt.EzvizMqttHandler(hass, api, entry.entry_id)
    handler._coordinator = data
    try:
        await data.settings.async_write("CAM001", MagicMock(return_value=True))
        timer = data.settings._refresh_cancel
        assert timer is not None
        handler._on_message(_status())
        await hass.async_block_till_done()
        assert data.settings._refresh_cancel is timer
        handler._on_message(_status())
        data.begin_shutdown()
        await hass.async_block_till_done()
        assert data.settings._refresh_cancel is None
    finally:
        await data.async_close()


async def test_status_while_refreshing_queues_one_trailing_read(hass, monkeypatch):
    """A report after the poll has started must not be lost or start parallel reads."""
    entry, api, data, *_ = entities(hass)
    handler = mqtt.EzvizMqttHandler(hass, api, entry.entry_id)
    handler._coordinator = data
    monkeypatch.setattr(setting_writes, "REFRESH_DELAY", 0.01)
    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()
    calls = 0

    async def read():
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
        else:
            finished.set()

    monkeypatch.setattr(data, "async_request_refresh", read)
    try:
        async with asyncio.timeout(2):
            handler._on_message(_status())
            await started.wait()
            handler._on_message(_status(value=False))
            handler._on_message(_status(value=False))
            await hass.async_block_till_done()
            assert calls == 1
            release.set()
            await finished.wait()
        assert calls == 2
        assert data.settings._refresh_cancel is None
    finally:
        release.set()
        await data.async_close()


async def test_stop_discards_queued_status(hass):
    entry, api, data, *_ = entities(hass)
    handler = mqtt.EzvizMqttHandler(hass, api, entry.entry_id)
    handler._coordinator = data
    try:
        handler._on_message(_status())
        handler._stopping.set()
        await hass.async_block_till_done()
        assert data.settings._refresh_cancel is None
    finally:
        await data.async_close()
