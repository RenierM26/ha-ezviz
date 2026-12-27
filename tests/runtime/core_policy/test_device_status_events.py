"""Channel-99 device reports through the real SDK decoder and HA event bus."""

from collections.abc import AsyncGenerator
from copy import deepcopy
from dataclasses import dataclass
import json
from typing import Any

from custom_components.ezviz_cloud import mqtt
from custom_components.ezviz_cloud.const import DOMAIN
from custom_components.ezviz_cloud.coordinator import EzvizDataUpdateCoordinator
from pyezvizapi.client import EzvizClient
from pyezvizapi.mqtt import MQTTClient
import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from tests.runtime.test_hardening import entities, entry_for
from tests.runtime.test_token_identity import identity_token


@dataclass
class Listener:
    """A single account with one registered camera."""

    handler: mqtt.EzvizMqttHandler
    coordinator: EzvizDataUpdateCoordinator
    sdk: MQTTClient
    device_id: str
    events: list[dict[str, Any]]
    raw: list[dict[str, Any]]

    async def deliver(self, message: dict[str, Any]) -> None:
        """Enter through the worker's normal JSON and callback path."""
        hass = self.coordinator.hass
        await hass.async_add_executor_job(
            self.sdk._handle_payload, json.dumps(message).encode()
        )
        await hass.async_block_till_done()
        snapshot = await hass.async_add_executor_job(self.handler.get_diagnostics)
        assert snapshot["delivery"]["callback_errors"] == 0
        assert snapshot["delivery"]["decode_errors"] == 0


@pytest.fixture
async def listener(hass: HomeAssistant) -> AsyncGenerator[Listener]:
    """Use synthetic identity and inventory without connecting to a broker."""
    entry, _, data, *_ = entities(hass)
    api = EzvizClient(token=identity_token(), on_token_updated=lambda _token: None)
    handler = mqtt.EzvizMqttHandler(hass, api, entry.entry_id)
    handler._coordinator = data
    sdk = api.get_mqtt_client(on_message_callback=handler._on_message)
    handler._mqtt = sdk
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "CAM001")}
    )
    case = Listener(handler, data, sdk, device.id, [], [])
    unsubscribe = hass.bus.async_listen(
        "ezviz_device_status_event", lambda event: case.events.append(dict(event.data))
    )
    unsubscribe_raw = hass.bus.async_listen(
        "ezviz_push_event", lambda event: case.raw.append(dict(event.data))
    )
    try:
        yield case
    finally:
        unsubscribe()
        unsubscribe_raw()
        await data.async_close()
        await hass.async_add_executor_job(api.close_session)


def _report(**fields: object) -> dict[str, Any]:
    return {
        "ext": {
            "x-type": "devStatus",
            "deviceSerial": "CAM001",
            "localIndex": "0",
            "key": "switch_3",
            "value": True,
            **fields,
        }
    }


@pytest.mark.parametrize(
    ("key", "value", "setting", "enabled"),
    [
        ("switch_1", False, "voice_prompt", False),
        ("switch_3", True, "status_led", True),
        ("switch_10", False, "infrared_light", False),
        ("switch_22", True, "sound", True),
        ("switch_29", True, "all_day_recording", True),
        ("switch_702", True, "logo_watermark", True),
        (
            "defence_setting",
            {"status": 1, "actor": "PRIVATE"},
            "alarm_notification",
            True,
        ),
        ("defence_setting", {"status": 0}, "alarm_notification", False),
    ],
)
async def test_status_event(
    listener: Listener, key: str, value: object, setting: str, enabled: bool
) -> None:
    """Only the approved fields reach HA; status is not an alarm or a write."""
    before = deepcopy(listener.coordinator.data)
    message = _report(
        key=key, version="v3", value=value, device_serial="CAM001", image="PRIVATE"
    )
    await listener.deliver(
        {"ext": json.dumps(message["ext"]), "deviceSerial": "CAM001"}
    )
    assert listener.events == [
        {
            "device_id": listener.device_id,
            "channel": 0,
            "setting": setting,
            "enabled": enabled,
        }
    ]
    assert listener.events[0]["enabled"] is enabled
    assert listener.coordinator.settings._refresh_cancel is not None
    assert listener.coordinator.data == before
    assert not listener.coordinator.channel_images
    assert not listener.raw
    assert listener.handler.last_notification is None


@pytest.mark.parametrize("feature_first", [True, False])
async def test_led_pair(
    listener: Listener, monkeypatch: pytest.MonkeyPatch, feature_first: bool
) -> None:
    """Coalesce LED representations without sliding the window or hiding changes."""
    now = 10.0
    monkeypatch.setattr(mqtt, "monotonic", lambda: now)
    feature = _report(
        version="v4",
        domain="IndicatorLight",
        key="IndicatorLightCfg",
        value={"enabled": True, "mode": "PRIVATE"},
    )
    switch = _report(version="v3")
    first, second = (feature, switch) if feature_first else (switch, feature)
    await listener.deliver(first)
    timer = listener.coordinator.settings._refresh_cancel
    assert timer is not None
    assert listener.events == [
        {
            "device_id": listener.device_id,
            "channel": 0,
            "setting": "status_led",
            "enabled": True,
        }
    ]
    now += 0.4
    await listener.deliver(second)
    assert len(listener.events) == 1
    now += 0.6
    await listener.deliver(first)
    await listener.deliver(_report(value=False))
    await listener.deliver(_report())
    assert [e["enabled"] for e in listener.events] == [True, True, False, True]
    assert listener.coordinator.settings._refresh_cancel is timer
    assert not listener.raw


async def test_independent_devices_and_settings(
    hass: HomeAssistant, listener: Listener, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only repeat reports for the same HA device and property compete."""
    monkeypatch.setattr(mqtt, "monotonic", lambda: 1.0)
    entry = listener.coordinator.config_entry
    assert entry is not None
    other = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "CAM002")}
    )
    listener.coordinator.data["CAM002"] = {}
    await listener.deliver(_report())
    await listener.deliver(_report(key="switch_29"))
    await listener.deliver(_report(deviceSerial="CAM002"))
    await listener.deliver(_report())
    assert [(e["device_id"], e["setting"]) for e in listener.events] == [
        (listener.device_id, "status_led"),
        (listener.device_id, "all_day_recording"),
        (other.id, "status_led"),
    ]
    await listener.deliver(
        {"ext": {"device_serial": "CAM001", "channel_type": 1, "msgId": "test"}}
    )
    assert len(listener.raw) == 1
    assert listener.raw[0]["device_id"] == listener.device_id
    assert len(listener.events) == 3
    assert listener.handler.last_notification is not None


async def test_unsupported_reports(hass: HomeAssistant, listener: Listener) -> None:
    """Keep an aggregate count, never vendor keys or values, even for unknown domains."""
    for fields in (
        {"key": "PRIVATE_PROPERTY", "value": {"secret": "PRIVATE_VALUE"}},
        {
            "version": "v4",
            "domain": "PRIVATE_DOMAIN",
            "key": "IndicatorLightCfg",
            "value": {"enabled": True},
        },
        {
            "version": "v4",
            "domain": "IndicatorLight",
            "key": "IndicatorLightCfg",
            "value": {"enabled": 1},
        },
        {"version": "v4"},
        {"version": "v5"},
        {"localIndex": "1"},
        {"value": 1},
        {"key": "defence_setting", "value": {"status": True}},
    ):
        await listener.deliver(_report(**fields))
    snapshot = await hass.async_add_executor_job(listener.handler.get_diagnostics)
    assert snapshot["unhandled_status_reports"] == 8
    assert "PRIVATE" not in json.dumps(snapshot)
    assert "CAM001" not in json.dumps(snapshot)
    assert listener.coordinator.settings._refresh_cancel is None
    assert not listener.events
    assert not listener.raw


async def test_invalid_identity_and_format(
    hass: HomeAssistant, listener: Listener
) -> None:
    """Invalid or ambiguous messages have no HA effect, even with an alarm alias."""
    for message in (
        {**_report(), "deviceSerial": "CAM002"},
        _report(device_serial="CAM002"),
        _report(deviceSerial="OTHER"),
        _report(version=None),
        _report(version=3),
        _report(localIndex="00"),
        _report(domain=None),
        _report(key=[]),
    ):
        await listener.deliver(message)
    snapshot = await hass.async_add_executor_job(listener.handler.get_diagnostics)
    assert "unhandled_status_reports" not in snapshot
    assert listener.coordinator.settings._refresh_cancel is None
    assert not listener.events
    assert not listener.raw


async def test_only_registered_enabled_device_for_entry(
    hass: HomeAssistant, listener: Listener
) -> None:
    """No anonymous, foreign-entry or disabled event targets; keep readback hints."""
    registry = dr.async_get(hass)
    registry.async_update_device(
        listener.device_id, disabled_by=dr.DeviceEntryDisabler.USER
    )
    registry.async_get_or_create(
        config_entry_id=entry_for(hass).entry_id, identifiers={(DOMAIN, "CAM002")}
    )
    for serial in ("CAM001", "CAM002", "CAM003"):
        listener.coordinator.data.setdefault(serial, {})
        await listener.deliver(_report(deviceSerial=serial))
    assert not listener.events
    assert listener.coordinator.settings._refresh_cancel is not None


@pytest.mark.parametrize("phase", ["stop", "shutdown", "removed"])
async def test_recheck_at_delivery(
    hass: HomeAssistant, listener: Listener, phase: str
) -> None:
    """Queued reports cannot outlive the current account or device membership."""
    listener.handler._on_message(_report())
    if phase == "stop":
        listener.handler._stopping.set()
    elif phase == "shutdown":
        listener.coordinator.begin_shutdown()
    else:
        listener.coordinator.data.clear()
    await hass.async_block_till_done()
    assert not listener.events
    assert listener.coordinator.settings._refresh_cancel is None
