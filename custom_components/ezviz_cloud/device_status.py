"""Project Channel-99 camera reports onto public Home Assistant settings."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pyezvizapi.constants import DeviceSwitchType
from pyezvizapi.devices.channels import camera_channels
from pyezvizapi.devices.observation import power_state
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

_VIDEO_FLAGS = {
    (
        "SupplementLightMgr",
        "ImageSupplementLightModeSwitchParams",
    ): "intelligent_fill_light",
    ("ImageAdjust", "MultiCameraColorBalanceSwitch"): "multi_camera_color_balance",
}
_RECORDING_MODES = {"event": "event", "allDay": "all_day", "preRolling": "pre_roll"}


@dataclass(frozen=True, slots=True)
class SettingReport:
    """Only normalized fields cross from the SDK worker to the HA loop."""

    channel: int
    setting: str
    value: bool | str
    unlisted_switch: int | None = None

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
            return SettingReport(0, "status_led", enabled)
        return None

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
    if not isinstance(enabled, bool):
        return None
    if setting := _VIDEO_FLAGS.get(feature):
        return SettingReport(channel, setting, enabled)
    if channel == 1 and feature == ("SoundSetting", "SoundPlan"):
        return SettingReport(channel, "alarm_sound_plan", enabled)
    if feature == ("LensCleaning", "DefogCfg"):
        if not enabled:
            return SettingReport(channel, "lens_defog", "off")
        if value.get("defogMode") in ("auto", "open"):
            return SettingReport(
                channel, "lens_defog", "auto" if value["defogMode"] == "auto" else "on"
            )
    return None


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
