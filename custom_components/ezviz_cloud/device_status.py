"""Project Channel-99 camera reports onto public Home Assistant settings."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pyezvizapi.constants import DeviceSwitchType
from pyezvizapi.devices.channels import camera_channels
from pyezvizapi.devices.observation import power_state
from pyezvizapi.devices.settings import NightFillLightMode
from pyezvizapi.push.notifications import DeviceStatusEvent

# Public names, not capability flags, write routes or evidence of delivery.
# In particular 451 is a mode and 458 is not proof of an unlock. Keep those
# reports numeric even if the device happens to send a boolean.
_SWITCH_SETTINGS = {
    DeviceSwitchType.ALARM_TONE: "voice_prompt",
    DeviceSwitchType.STREAM_ADAPTIVE: "stream_adaptive",
    DeviceSwitchType.LIGHT: "status_led",
    DeviceSwitchType.INTELLIGENT_ANALYSIS: "intelligent_analysis",
    DeviceSwitchType.LOG_UPLOAD: "log_upload",
    DeviceSwitchType.DEFENCE_PLAN: "defence_plan",
    DeviceSwitchType.PRIVACY: "privacy",
    DeviceSwitchType.SOUND_LOCALIZATION: "sound_localization",
    DeviceSwitchType.CRUISE: "cruise",
    DeviceSwitchType.INFRARED_LIGHT: "infrared_light",
    DeviceSwitchType.WIFI: "wifi",
    DeviceSwitchType.WIFI_MARKETING: "wifi_marketing",
    DeviceSwitchType.WIFI_LIGHT: "wifi_status_light",
    DeviceSwitchType.PLUG: "plug",
    DeviceSwitchType.SLEEP: "sleep",
    DeviceSwitchType.SOUND: "sound",
    DeviceSwitchType.BABY_CARE: "baby_care",
    DeviceSwitchType.LOGO: "logo",
    DeviceSwitchType.MOBILE_TRACKING: "motion_tracking",
    DeviceSwitchType.CHANNELOFFLINE: "channel_offline_notify",
    DeviceSwitchType.ALL_DAY_VIDEO: "all_day_recording",
    DeviceSwitchType.AUTO_SLEEP: "auto_sleep",
    DeviceSwitchType.ROAMING_STATUS: "roaming_status",
    DeviceSwitchType.DEVICE_4G: "device_4g",
    DeviceSwitchType.ALARM_REMIND_MODE: "alarm_remind_mode",
    DeviceSwitchType.OUTDOOR_RINGING_SOUND: "outdoor_ringing_sound",
    DeviceSwitchType.INTELLIGENT_PQ_SWITCH: "intelligent_picture_quality",
    DeviceSwitchType.DEVICE_HUMAN_RELATE_LIGHT: "human_activated_light",
    DeviceSwitchType.DOORBELL_TALK: "doorbell_talk",
    DeviceSwitchType.HUMAN_INTELLIGENT_DETECTION: "people_detection",
    DeviceSwitchType.LIGHT_FLICKER: "flicker_light_on_movement",
    DeviceSwitchType.ALARM_LIGHT: "alarm_light",
    DeviceSwitchType.ALARM_LIGHT_RELEVANCE: "pir_motion_activated_light",
    DeviceSwitchType.TAMPER_ALARM: "tamper_alarm",
    DeviceSwitchType.DETECTION_TYPE: "switch_451",
    DeviceSwitchType.REMOTE_UNLOCK: "switch_458",
    DeviceSwitchType.OUTLET_RECOVER: "outlet_power_recover",
    DeviceSwitchType.WIDE_DYNAMIC_RANGE: "wdr",
    DeviceSwitchType.CHIME_INDICATOR_LIGHT: "chime_indicator_light",
    DeviceSwitchType.DISTORTION_CORRECTION: "distortion_correction",
    DeviceSwitchType.TRACKING: "follow_movement",
    DeviceSwitchType.CRUISE_TRACKING: "cruise_tracking",
    DeviceSwitchType.PARTIAL_IMAGE_OPTIMIZE: "partial_image_optimize",
    DeviceSwitchType.FEATURE_TRACKING: "auto_zoom_tracking",
    DeviceSwitchType.LOGO_WATERMARK: "logo_watermark",
}

# The traced app routes for these flags are Video/1. Don't assume a
# sibling lens (or another resource with the same property) implements them.
_VIDEO_ONE_FLAGS = {
    ("SoundSetting", "SoundPlan"): ("alarm_sound_plan", "enabled"),
    ("SoundSetting", "MutePlan"): ("mute_schedule", "enabled"),
    ("AudioMgr", "MicAdaptive"): ("microphone_auto_gain", "gainEnabled"),
    ("AudioMgr", "AudioSourceEnhancement"): ("audio_source_enhancement", "enabled"),
    ("AudioMgr", "DirectionalPickup"): ("directional_pickup", "enabled"),
    ("ImageExposure", "AntiBandingParams"): ("anti_banding", "enabled"),
    ("ImageEnhance", "LowLightImageEnhanceCfg"): ("low_light_enhancement", "enabled"),
    ("FillLight", "NightVisionAdaptMode"): ("adaptive_night_vision", "enabled"),
    ("RecordStorage", "RecordCompressionParams"): ("smart_compression", "enabled"),
    ("VehicleDetections", "VehicleTraceSwitch"): ("vehicle_tracking", "enabled"),
    ("PTZMasterSlaveTrace", "LinkedTrackingAdvancedCfg"): (
        "linked_tracking_takeover",
        "trackingTakeoverEnabled",
    ),
    ("PTZTrace", "AutoTraceParams"): ("tracking_zoom", "trackZoomEnabled"),
    ("SensorLight", "RadarFMCfg"): ("radar_interference_suppression", "enabled"),
    ("EnergySaving", "WakeupStrategyCfg"): ("timed_wakeup", "enabled"),
}
# Fixed labels only. Never use vendor-supplied strings as diagnostic keys.
_V4_HINTS = {
    ("BatteryMgr", "BatteryStatus"): "battery_status",
    ("LaserMgr", "LaserSwitch"): "laser_switch",
    ("ObjectRemoval", "ObjectRemovalDetectionStatus"): "object_removal",
    ("VideoIntercomTargetTracking", "TargetTrackingParams"): "intercom_target_tracking",
}
_NIGHT_FILL_MODES = {
    NightFillLightMode.OFF: "off",
    NightFillLightMode.INFRARED: "infrared",
    NightFillLightMode.SMART: "smart",
}
_RECORDING_MODES = {"event": "event", "allDay": "all_day", "preRolling": "pre_roll"}


@dataclass(frozen=True, slots=True)
class SettingReport:
    """Only normalized fields cross from the SDK worker to the HA loop."""

    channel: int
    setting: str
    value: bool | str
    unlisted_switch: int | None = None
    level: int | None = None

    def matches_camera(self, data: Mapping[str, Any]) -> bool:
        """Validate scope against the receiving entry's latest poll at delivery."""
        if self.channel and not any(
            route.channel_no == self.channel for route in camera_channels(data)
        ):
            return False
        if self.unlisted_switch is None:
            return True
        # Do not trust an arbitrary numeric key. The flattened switches map can
        # collapse sibling channels; only raw, matching rows establish this ID.
        rows = data.get("SWITCH")
        if not isinstance(rows, (list, tuple)):
            return False
        return any(
            isinstance(row, Mapping)
            and type(row.get("type")) is int
            and row["type"] == self.unlisted_switch
            and str(row.get("channelNo", 0)) == str(self.channel)
            and power_state(row.get("enable")) is not None
            for row in rows
        )


def unmapped_v4_bucket(status: DeviceStatusEvent) -> str | None:
    """Classify a valid but unprojected v4 envelope without retaining its content."""
    if status.version != "v4" or status.domain is None:
        return None
    if hint := _V4_HINTS.get((status.domain, status.key)):
        return hint
    value = status.value
    if isinstance(value, bool):
        return "other_boolean"
    if isinstance(value, (int, float)):
        return "other_number"
    if isinstance(value, dict):
        return "other_object"
    if isinstance(value, list):
        return "other_array"
    if isinstance(value, str):
        return "other_string"
    return "other_null" if value is None else None


def _video_one_report(
    feature: tuple[str, str], value: dict[str, Any]
) -> SettingReport | None:
    """Read only the field defined for this specific Video/1 property."""
    if flag := _VIDEO_ONE_FLAGS.get(feature):
        name, field = flag
        state = value.get(field)
        return SettingReport(1, name, state) if isinstance(state, bool) else None
    if feature == ("ImageBacklight", "WDR"):
        # The IoT observation is distinct from the binary v3 switch 604.
        state = value.get("hdrSwitchEnabled")
        level = value.get("WDRLevel1")
        if state in ("open", "close") and type(level) is int and 0 <= level <= 100:
            return SettingReport(1, "iot_wdr", state == "open", level=level)
    return None


def _fill_report(channel: int, value: dict[str, Any]) -> SettingReport | None:
    """Keep bare flags separate from the app's three-way night picker."""
    enabled = value.get("enabled")
    if not isinstance(enabled, bool):
        return None
    if "supplementLightSwitchMode" not in value:
        return SettingReport(channel, "intelligent_fill_light", enabled)
    if channel == 1:
        pair = enabled, value["supplementLightSwitchMode"]
        for mode, name in _NIGHT_FILL_MODES.items():
            if pair == mode.value:
                return SettingReport(channel, "night_fill_mode", name)
    return None


def _feature_report(status: DeviceStatusEvent) -> SettingReport | None:
    """Read only known v4 fields; never forward a feature object or free text."""
    channel, value = status.channel, status.value
    if status.domain is None or not isinstance(value, dict):
        return None
    feature = (status.domain, status.key)
    enabled = value.get("enabled")
    if channel == 0:
        if feature == ("IndicatorLight", "IndicatorLightCfg") and isinstance(
            enabled, bool
        ):
            mode = value.get("mode")
            if mode == "nightMode":
                return SettingReport(0, "indicator_night_mode", enabled)
            if mode == "lightKeepOn":
                return SettingReport(0, "status_led", enabled)
        return None

    if feature == ("SupplementLightMgr", "ImageSupplementLightModeSwitchParams"):
        return _fill_report(channel, value)
    if feature == ("RecordStorage", "RecordMode"):
        mode = value.get("recordMode")
        if isinstance(mode, str) and (name := _RECORDING_MODES.get(mode)):
            return SettingReport(channel, "recording_mode", name)
        return None
    if feature == ("ImageAdjustment", "WideAngleMode"):
        state = value.get("type")
        if type(state) is int and state in (0, 1):
            return SettingReport(channel, "wide_angle_mode", bool(state))
        return None
    if isinstance(enabled, bool):
        if feature == ("ImageAdjust", "MultiCameraColorBalanceSwitch"):
            return SettingReport(channel, "multi_camera_color_balance", enabled)
        if feature == ("LensCleaning", "DefogCfg"):
            if not enabled:
                return SettingReport(channel, "lens_defog", "off")
            if value.get("defogMode") in ("auto", "open"):
                mode = "auto" if value["defogMode"] == "auto" else "on"
                return SettingReport(channel, "lens_defog", mode)
    return _video_one_report(feature, value) if channel == 1 else None


def setting_report(status: DeviceStatusEvent) -> SettingReport | None:
    """Select a supported report without inferring device or alarm state."""
    if status.version == "v4":
        return _feature_report(status)
    if status.domain is not None or status.version not in (None, "", "v3"):
        return None
    value = status.value
    if (
        status.channel == 0
        and status.key == "defence_setting"
        and isinstance(value, dict)
    ):
        state = value.get("status")
        if type(state) is int and state in (0, 1):
            return SettingReport(0, "alarm_notification", bool(state))
        return None
    if not isinstance(value, bool):
        return None
    if (kind := status.switch_type) is not None and (
        name := _SWITCH_SETTINGS.get(kind)
    ):
        return SettingReport(status.channel, name, value)
    if (number := status.switch_id) is not None and number <= 9999:
        return SettingReport(status.channel, f"switch_{number}", value, number)
    return None
