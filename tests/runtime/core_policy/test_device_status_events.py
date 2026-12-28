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
        value={"enabled": True, "mode": "lightKeepOn", "extra": "PRIVATE"},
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


@pytest.mark.parametrize(
    ("number", "setting"),
    [
        (2, "stream_adaptive"),
        (4, "intelligent_analysis"),
        (5, "log_upload"),
        (6, "defence_plan"),
        (7, "privacy"),
        (8, "sound_localization"),
        (9, "cruise"),
        (11, "wifi"),
        (12, "wifi_marketing"),
        (13, "wifi_status_light"),
        (14, "plug"),
        (21, "sleep"),
        (23, "baby_care"),
        (24, "logo"),
        (25, "motion_tracking"),
        (26, "channel_offline_notify"),
        (32, "auto_sleep"),
        (34, "roaming_status"),
        (35, "device_4g"),
        (37, "alarm_remind_mode"),
        (39, "outdoor_ringing_sound"),
        (40, "intelligent_picture_quality"),
        (41, "human_activated_light"),
        (101, "doorbell_talk"),
        (200, "people_detection"),
        (301, "flicker_light_on_movement"),
        (303, "alarm_light"),
        (305, "pir_motion_activated_light"),
        (306, "tamper_alarm"),
        (451, "switch_451"),
        (458, "switch_458"),
        (600, "outlet_power_recover"),
        (604, "wdr"),
        (611, "chime_indicator_light"),
        (617, "distortion_correction"),
        (650, "follow_movement"),
        (651, "cruise_tracking"),
        (700, "partial_image_optimize"),
        (701, "auto_zoom_tracking"),
    ],
)
async def test_additional_switches(
    listener: Listener, number: int, setting: str
) -> None:
    """Accept only real booleans and keep every public label stable."""
    key = f"switch_{number}"
    await listener.deliver(_report(key=key, value=1))
    assert listener.coordinator.settings._refresh_cancel is None
    for enabled in (True, False):
        await listener.deliver(_report(key=key, version="v3", value=enabled))
    assert listener.events == [
        {
            "device_id": listener.device_id,
            "channel": 0,
            "setting": setting,
            "enabled": enabled,
        }
        for enabled in (True, False)
    ]
    assert listener.coordinator.settings._refresh_cancel is not None
    assert not listener.raw
    assert listener.handler.last_notification is None


def _video(index: str) -> dict[str, str]:
    return {"resourceIdentifier": "Video", "localIndex": index}


async def test_channel_isolation(
    listener: Listener, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A device-wide flag and two video channels have independent windows."""
    monkeypatch.setattr(mqtt, "monotonic", lambda: 1.0)
    data = listener.coordinator.data["CAM001"]
    data["resourceInfos"] = [_video("2"), _video("1")]
    before = deepcopy(data)
    for index in ("0", "1", "2", "2", "0", "1", "3"):
        await listener.deliver(_report(key="switch_7", localIndex=index))
    assert [(e["channel"], e["setting"]) for e in listener.events] == [
        (0, "privacy"),
        (1, "privacy"),
        (2, "privacy"),
    ]
    assert data == before
    assert not listener.raw


async def test_recheck_channel_on_delivery(
    hass: HomeAssistant, listener: Listener
) -> None:
    """A queued report cannot follow a removed or now-ambiguous video route."""
    data = listener.coordinator.data["CAM001"]
    data["resourceInfos"] = [_video("2")]
    listener.handler._on_message(_report(key="switch_200", localIndex="2"))
    data["resourceInfos"].clear()
    await hass.async_block_till_done()
    data["resourceInfos"] = [
        _video("2"),
        {**_video("2"), "resourceIdentifier": "Video_1"},
    ]
    await listener.deliver(_report(key="switch_200", localIndex="2"))
    assert not listener.events
    assert listener.coordinator.settings._refresh_cancel is None


async def test_inventory_backed_switches(listener: Listener) -> None:
    """Label unmapped H9c-style switches by number, not by guessed meaning."""
    data = listener.coordinator.data["CAM001"]
    data["resourceInfos"] = [_video("1"), _video("2")]
    data["SWITCH"] = [
        {"type": 31, "enable": 0},
        {"type": 38, "channelNo": "0", "enable": True},
        {"type": 42, "channelNo": 0, "enable": 1},
        {"type": 999, "channelNo": "2", "enable": "0"},
    ]
    for number, index in ((31, "0"), (38, "0"), (42, "0"), (999, "2")):
        await listener.deliver(_report(key=f"switch_{number}", localIndex=index))
    assert [(e["channel"], e["setting"]) for e in listener.events] == [
        (0, "switch_31"),
        (0, "switch_38"),
        (0, "switch_42"),
        (2, "switch_999"),
    ]
    assert listener.coordinator.settings._refresh_cancel is not None
    assert not listener.raw


async def test_no_unverified_switches(listener: Listener) -> None:
    """No free-form keys, numeric aliases, sibling channels or capability guesses."""
    data = listener.coordinator.data["CAM001"]
    data["resourceInfos"] = [_video("1"), _video("2")]
    data["switches"] = {999: True}
    await listener.deliver(_report(key="switch_999"))
    data["SWITCH"] = [
        {"type": 31, "enable": True},
        {"type": 38, "channelNo": 2, "enable": True},
        {"type": 42, "channelNo": 1, "enable": "invalid"},
        {"type": 999, "channelNo": True, "enable": 1},
        {"type": 12345, "channelNo": 1, "enable": 0},
    ]
    for key in (
        "switch_31",
        "switch_38",
        "switch_42",
        "switch_999",
        "switch_12345",
        "switch_03",
        "switch_\uff13",
        "switch_1_PRIVATE",
        "switch_0",
        "switch_99999999999",
    ):
        await listener.deliver(_report(key=key, localIndex="1"))
    await listener.deliver(_report(key="switch_31", domain="PRIVATE"))
    await listener.deliver(_report(key="switch_31", value="true"))
    assert not listener.events
    assert not listener.raw
    assert listener.coordinator.settings._refresh_cancel is None


@pytest.mark.parametrize(
    ("domain", "key", "payload", "setting", "expected"),
    [
        (
            "SupplementLightMgr",
            "ImageSupplementLightModeSwitchParams",
            {"enabled": True},
            "intelligent_fill_light",
            True,
        ),
        (
            "ImageAdjust",
            "MultiCameraColorBalanceSwitch",
            {"enabled": False},
            "multi_camera_color_balance",
            False,
        ),
        (
            "SoundSetting",
            "SoundPlan",
            {"enabled": False, "plan": ["PRIVATE"]},
            "alarm_sound_plan",
            False,
        ),
        ("ImageAdjustment", "WideAngleMode", {"type": 1}, "wide_angle_mode", True),
        ("ImageAdjustment", "WideAngleMode", {"type": 0}, "wide_angle_mode", False),
        (
            "RecordStorage",
            "RecordMode",
            {"recordMode": "event"},
            "recording_mode",
            "event",
        ),
        (
            "RecordStorage",
            "RecordMode",
            {"recordMode": "allDay"},
            "recording_mode",
            "all_day",
        ),
        (
            "RecordStorage",
            "RecordMode",
            {"recordMode": "preRolling"},
            "recording_mode",
            "pre_roll",
        ),
        (
            "LensCleaning",
            "DefogCfg",
            {"enabled": True, "defogMode": "auto"},
            "lens_defog",
            "auto",
        ),
        (
            "LensCleaning",
            "DefogCfg",
            {"enabled": True, "defogMode": "open"},
            "lens_defog",
            "on",
        ),
        (
            "LensCleaning",
            "DefogCfg",
            {"enabled": False, "defogMode": "auto"},
            "lens_defog",
            "off",
        ),
    ],
)
async def test_video_features(
    listener: Listener,
    domain: str,
    key: str,
    payload: dict[str, Any],
    setting: str,
    expected: str | bool,
) -> None:
    """Project only one typed field, not a whole schedule, mode object or URL."""
    data = listener.coordinator.data["CAM001"]
    data["resourceInfos"] = [_video("1")]
    before = deepcopy(data)
    await listener.deliver(
        _report(
            localIndex="1",
            version="v4",
            domain=domain,
            key=key,
            value={**payload, "extra": "PRIVATE"},
        )
    )
    field = "enabled" if isinstance(expected, bool) else "value"
    assert listener.events == [
        {
            "device_id": listener.device_id,
            "channel": 1,
            "setting": setting,
            field: expected,
        }
    ]
    assert type(listener.events[0][field]) is type(expected)
    assert listener.coordinator.settings._refresh_cancel is not None
    assert data == before
    assert not listener.raw
    assert not listener.coordinator.channel_images
    assert listener.handler.last_notification is None


async def test_modes_deduplicate_independently(
    listener: Listener, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preserve different modes and immediate reversals even within a second."""
    monkeypatch.setattr(mqtt, "monotonic", lambda: 2.0)
    listener.coordinator.data["CAM001"]["resourceInfos"] = [_video("1")]
    for mode in ("event", "event", "preRolling", "event"):
        await listener.deliver(
            _report(
                version="v4",
                localIndex="1",
                domain="RecordStorage",
                key="RecordMode",
                value={"recordMode": mode},
            )
        )
    assert [e["value"] for e in listener.events] == ["event", "pre_roll", "event"]


async def test_unknown_feature_values(hass: HomeAssistant, listener: Listener) -> None:
    """Never infer from similar keys, wrong scopes, arbitrary text or truthy values."""
    listener.coordinator.data["CAM001"]["resourceInfos"] = [_video("1"), _video("2")]
    for index, domain, key, value in (
        ("0", "RecordStorage", "RecordMode", {"recordMode": "event"}),
        ("1", "RecordStorage", "RecordMode", {"recordMode": "PRIVATE"}),
        ("1", "RecordStorage", "RecordMode", {"recordMode": ["event"]}),
        ("1", "PRIVATE", "RecordMode", {"recordMode": "event"}),
        ("1", "ImageAdjust", "MultiCameraColorBalanceSwitch", {"enabled": 1}),
        ("1", "ImageAdjustment", "WideAngleMode", {"type": True}),
        ("1", "LensCleaning", "DefogCfg", {"enabled": True, "defogMode": "PRIVATE"}),
        ("1", "LensCleaning", "DefogCfg", {"enabled": "false"}),
        ("1", "IndicatorLight", "IndicatorLightCfg", {"enabled": True}),
        ("2", "SoundSetting", "SoundPlan", {"enabled": True}),
        ("3", "SoundSetting", "SoundPlan", {"enabled": True}),
        ("1", "SoundSetting", "SoundPlan", {"plan": [{"enabled": True}]}),
        ("1", "SoundSetting", "SoundPlan", "PRIVATE"),
    ):
        await listener.deliver(
            _report(
                version="v4",
                localIndex=index,
                domain=domain,
                key=key,
                value=value,
            )
        )
    await listener.deliver(
        _report(key="defence_setting", localIndex="1", value={"status": 1})
    )
    await listener.deliver(
        _report(
            version="v3",
            localIndex="1",
            domain="SoundSetting",
            key="SoundPlan",
            value={"enabled": True},
        )
    )
    snapshot = await hass.async_add_executor_job(listener.handler.get_diagnostics)
    assert snapshot["unhandled_status_reports"] == 15
    assert "PRIVATE" not in json.dumps(snapshot)
    assert not listener.events
    assert not listener.raw
    assert listener.coordinator.settings._refresh_cancel is None


def _feature(domain: str, key: str, value: object, index: str = "1") -> dict[str, Any]:
    return _report(version="v4", localIndex=index, domain=domain, key=key, value=value)


@pytest.mark.parametrize(
    ("domain", "key", "field", "setting"),
    [
        ("AudioMgr", "MicAdaptive", "gainEnabled", "microphone_auto_gain"),
        ("AudioMgr", "AudioSourceEnhancement", "enabled", "audio_source_enhancement"),
        ("AudioMgr", "DirectionalPickup", "enabled", "directional_pickup"),
        ("SoundSetting", "MutePlan", "enabled", "mute_schedule"),
        ("ImageExposure", "AntiBandingParams", "enabled", "anti_banding"),
        ("ImageEnhance", "LowLightImageEnhanceCfg", "enabled", "low_light_enhancement"),
        ("FillLight", "NightVisionAdaptMode", "enabled", "adaptive_night_vision"),
        ("RecordStorage", "RecordCompressionParams", "enabled", "smart_compression"),
        ("VehicleDetections", "VehicleTraceSwitch", "enabled", "vehicle_tracking"),
        (
            "PTZMasterSlaveTrace",
            "LinkedTrackingAdvancedCfg",
            "trackingTakeoverEnabled",
            "linked_tracking_takeover",
        ),
        ("PTZTrace", "AutoTraceParams", "trackZoomEnabled", "tracking_zoom"),
        ("SensorLight", "RadarFMCfg", "enabled", "radar_interference_suppression"),
        ("EnergySaving", "WakeupStrategyCfg", "enabled", "timed_wakeup"),
    ],
)
async def test_video_one_flags(
    listener: Listener, domain: str, key: str, field: str, setting: str
) -> None:
    """Match the exact channel, domain and field, not a nested or similar flag."""
    data = listener.coordinator.data["CAM001"]
    data["resourceInfos"] = [_video("1"), _video("2")]
    before = deepcopy(data)
    for invalid in (None, 0, 1, "true", [], {}):
        await listener.deliver(_feature(domain, key, {field: invalid}))
    for index in ("0", "2"):
        await listener.deliver(_feature(domain, key, {field: True}, index))
    await listener.deliver(_feature("wrong", key, {field: True}))
    await listener.deliver(_feature(domain, key, {"plan": [{field: True}]}))
    if field != "enabled":
        await listener.deliver(_feature(domain, key, {"enabled": True}))
    assert not listener.events
    assert listener.coordinator.settings._refresh_cancel is None
    for enabled in (True, False):
        await listener.deliver(
            _feature(domain, key, {field: enabled, "plan": ["PRIVATE"]})
        )
    assert listener.events == [
        {
            "device_id": listener.device_id,
            "channel": 1,
            "setting": setting,
            "enabled": enabled,
        }
        for enabled in (True, False)
    ]
    assert listener.coordinator.settings._refresh_cancel is not None
    assert data == before
    assert not listener.raw
    assert listener.handler.last_notification is None


@pytest.mark.parametrize("feature_first", [True, False])
async def test_indicator_modes(
    listener: Listener, monkeypatch: pytest.MonkeyPatch, feature_first: bool
) -> None:
    """Only the regular indicator can be the second half of a switch-3 pair."""
    monkeypatch.setattr(mqtt, "monotonic", lambda: 1.0)

    def indicator(mode: str, enabled: bool = True) -> dict[str, Any]:
        return _feature(
            "IndicatorLight",
            "IndicatorLightCfg",
            {"enabled": enabled, "mode": mode},
            "0",
        )

    led = indicator("lightKeepOn")
    switch = _report(version="v3")
    first, last = (led, switch) if feature_first else (switch, led)
    for message in (
        first,
        indicator("nightMode"),
        last,
        indicator("nightMode"),
        indicator("nightMode", False),
        indicator("lightKeepOn", False),
    ):
        await listener.deliver(message)
    assert [(e["setting"], e["enabled"]) for e in listener.events] == [
        ("status_led", True),
        ("indicator_night_mode", True),
        ("indicator_night_mode", False),
        ("status_led", False),
    ]
    assert all(e["channel"] == 0 for e in listener.events)
    assert not listener.raw


async def test_night_fill_modes(
    listener: Listener, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changing from infrared to smart does not change the enabled flag."""
    monkeypatch.setattr(mqtt, "monotonic", lambda: 1.0)
    listener.coordinator.data["CAM001"]["resourceInfos"] = [_video("1"), _video("2")]

    def fill(enabled: object, mode: object, index: str = "1") -> dict[str, Any]:
        return _feature(
            "SupplementLightMgr",
            "ImageSupplementLightModeSwitchParams",
            {"enabled": enabled, "supplementLightSwitchMode": mode},
            index,
        )

    for message in (
        fill(True, "PRIVATE"),
        fill(True, []),
        fill(True, None),
        fill(1, "irLight"),
        fill(False, "eventIntelligence"),
        fill(True, "irLight", "2"),
    ):
        await listener.deliver(message)
    assert not listener.events
    assert listener.coordinator.settings._refresh_cancel is None
    for message in (
        fill(False, "irLight"),
        fill(True, "irLight"),
        fill(True, "irLight"),
        fill(True, "eventIntelligence"),
        fill(True, "irLight"),
    ):
        await listener.deliver(message)
    assert listener.events == [
        {
            "device_id": listener.device_id,
            "channel": 1,
            "setting": "night_fill_mode",
            "value": mode,
        }
        for mode in ("off", "infrared", "smart", "infrared")
    ]
    assert not listener.raw


async def test_wdr_level_reports(
    listener: Listener, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deduplicate the full WDR observation, independent of legacy switch 604."""
    monkeypatch.setattr(mqtt, "monotonic", lambda: 8.0)
    listener.coordinator.data["CAM001"]["resourceInfos"] = [_video("1"), _video("2")]

    def wdr(state: object, level: object, index: str = "1") -> dict[str, Any]:
        return _feature(
            "ImageBacklight",
            "WDR",
            {"hdrSwitchEnabled": state, "WDRLevel1": level, "extra": "PRIVATE"},
            index,
        )

    for bad in (-1, 101, 0.0, "10", True, None, []):
        await listener.deliver(wdr("open", bad))
    for wrong in ("on", True, 1, None, {}):
        await listener.deliver(wdr(wrong, 0))
    for index in ("0", "2"):
        await listener.deliver(wdr("open", 50, index))
    await listener.deliver(
        _feature("ImageBacklight", "WDR", {"hdrSwitchEnabled": "open"})
    )
    assert not listener.events
    assert listener.coordinator.settings._refresh_cancel is None
    for message in (
        wdr("close", 0),
        wdr("open", 0),
        wdr("open", 0),
        wdr("open", 50),
        wdr("open", 100),
        wdr("close", 100),
    ):
        await listener.deliver(message)
    assert listener.events == [
        {
            "device_id": listener.device_id,
            "channel": 1,
            "setting": "iot_wdr",
            "enabled": enabled,
            "level": level,
        }
        for enabled, level in (
            (False, 0),
            (True, 0),
            (True, 50),
            (True, 100),
            (False, 100),
        )
    ]
    await listener.deliver(_report(key="switch_604", value=False))
    assert listener.events[-1] == {
        "device_id": listener.device_id,
        "channel": 0,
        "setting": "wdr",
        "enabled": False,
    }
    assert not listener.raw


async def test_v4_discovery_counts(hass: HomeAssistant, listener: Listener) -> None:
    """Report fixed families and shapes only; never publish arbitrary payloads."""
    for domain, key in (
        ("BatteryMgr", "BatteryStatus"),
        ("LaserMgr", "LaserSwitch"),
        ("ObjectRemoval", "ObjectRemovalDetectionStatus"),
        ("VideoIntercomTargetTracking", "TargetTrackingParams"),
    ):
        await listener.deliver(
            _feature(domain, key, {"enabled": True, "text": "PRIVATE"})
        )
    for value in (True, 17, 0.5, "PRIVATE", None, ["PRIVATE"], {"PRIVATE": True}):
        await listener.deliver(_feature("PRIVATE_DOMAIN", "BatteryStatus", value))
    await listener.deliver(_report(key="PRIVATE", version="v3"))
    await listener.deliver(
        _report(deviceSerial="OTHER", version="v4", domain="PRIVATE")
    )
    snapshot = await hass.async_add_executor_job(listener.handler.get_diagnostics)
    assert snapshot["unhandled_status_reports"] == 12
    assert snapshot["unmapped_v4"] == {
        "battery_status": 1,
        "laser_switch": 1,
        "object_removal": 1,
        "intercom_target_tracking": 1,
        "other_boolean": 1,
        "other_number": 2,
        "other_string": 1,
        "other_null": 1,
        "other_array": 1,
        "other_object": 1,
    }
    await listener.deliver(_feature("PRIVATE", "new", True))
    updated = await hass.async_add_executor_job(listener.handler.get_diagnostics)
    assert updated["unmapped_v4"]["other_boolean"] == 2
    assert snapshot["unmapped_v4"]["other_boolean"] == 1
    assert not any(
        s in json.dumps(updated)
        for s in ("PRIVATE", "CAM001", "BatteryStatus", "LaserMgr")
    )
    assert not listener.events
    assert listener.coordinator.settings._refresh_cancel is None
    assert not listener.raw
    assert listener.handler.last_notification is None


async def test_ambiguous_indicator_modes(
    hass: HomeAssistant, listener: Listener
) -> None:
    """Neither guessing the main light nor merging with switch 3 is safe."""
    for value in (
        {"enabled": True},
        {"enabled": False, "mode": "PRIVATE"},
        {"enabled": True, "mode": "NightMode"},
        {"enabled": False, "mode": []},
        {"enabled": False, "mode": None},
        {"enabled": 1, "mode": "lightKeepOn"},
        {"enabled": "false", "mode": "nightMode"},
    ):
        await listener.deliver(
            _feature("IndicatorLight", "IndicatorLightCfg", value, "0")
        )
    assert not listener.events
    assert listener.coordinator.settings._refresh_cancel is None
    snapshot = await hass.async_add_executor_job(listener.handler.get_diagnostics)
    assert snapshot["unhandled_status_reports"] == 7
    assert "PRIVATE" not in json.dumps(snapshot)
    await listener.deliver(_report(version="v3"))
    assert [e["setting"] for e in listener.events] == ["status_led"]
