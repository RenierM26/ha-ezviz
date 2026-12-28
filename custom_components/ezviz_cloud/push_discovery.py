"""Bounded, opt-in Channel-99 callback observations, local to one loaded account."""

import asyncio
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
import hashlib
from itertools import islice
import json
import secrets
from time import monotonic
from typing import Any

from pyezvizapi.devices.intercom_events import intercom_event_type
from pyezvizapi.push.notifications import summarize_notification

from .device_status import SettingReport

_MAX_ROWS = 256
_SAMPLE_BUDGET = 1024 * 1024
_MAX_BYTES = 16384
_RETENTION_SECONDS = 24 * 60 * 60
# Vocabulary only. These pairs are public FEATURE_INFO schema in SDK 3.1.0's
# page_list_response fixture, not evidence of delivery or property semantics.
_PUBLIC_FEATURES = frozenset(
    [
        "AudioMgr/AudioSourceEnhancement",
        "AudioMgr/DirectionalPickup",
        "AudioMgr/MicAdaptive",
        "BatCustomSpecial/WorkRecordMode",
        "BatteryMgr/BatteryStatus",
        "CallSignalMgr/CallParams",
        "CloudStorage/CloudBackupUploadRule",
        "CloudStorage/CloudTriggerRule",
        "CloudStorage/CloudTriggerStatus",
        "DeviceAuth/DevceAuthRelatedRule",
        "DisplayScreen/BrithtnessCfg",
        "DoorLockCtrl/DoorLockStatus",
        "DoorLockMgr/MessagePlanCfg",
        "DoorLockMgr/WeatherReminderPlan",
        "EZLink/LocalLink",
        "EZLink/SceneLink",
        "EnergySaving/EnergyModeCfg",
        "EnergySaving/HardwareEnergySaving",
        "EnergySaving/WakeupStrategyCfg",
        "EventSubscription/DefencePlan",
        "FaceContrast/StrangerDetectionCfg",
        "FillLight/NightVisionAdaptMode",
        "FoVMgr/FoVCfg",
        "HDD/HDDRecordEncCfg",
        "HDD/HDDStatusList",
        "HDD/HDDWorkMode",
        "HomeKitAccess/HomeKitAccessParam",
        "HumanDetection/HumanDetectionParam",
        "HumanDetection/HumanDetectionSwitch",
        "HumanDetection/LongStayTime",
        "ImageAdjust/MultiCameraColorBalanceSwitch",
        "ImageAdjustment/WideAngleMode",
        "ImageBacklight/WDR",
        "ImageEnhance/LowLightImageEnhanceCfg",
        "ImageExposure/AntiBandingParams",
        "IndicatorLight/IndicatorLightCfg",
        "InfoMgr/DeviceLongitudeLatitude",
        "IntelligentAPP/DownloadedAPP",
        "IntelligentAPP/DynamicReservedResource",
        "KeyMgr/CardKeyInfo",
        "KeypadMgr/KeypadLinkageParam",
        "LaserMgr/LaserLinkSwitch",
        "LaserMgr/LaserSwitch",
        "LensCleaning/DefogCfg",
        "LensPrivacyCover/LensPrivacyCoverModeParams",
        "LightControl/Lightness",
        "LightCtrl/Brightness",
        "LightCtrl/ColorTemperature",
        "LightCtrl/NightLightCfg",
        "LightCtrl/NightLightEnable",
        "LocationMgr/LocateCfg",
        "Loitering/LoiteringEnable",
        "Microphone/MicrophoneVolume",
        "MotorVehiclesAnalysis/PlateRecognitionCfg",
        "NetworkSecurityProtection/PortSecurity",
        "NoiseSense/NoiseDetectionParams",
        "ObjectRemoval/ObjectRemovalDetectionStatus",
        "PTZMaintenance/HomingPreset",
        "PTZManualCtrl/HighPrecisionPTZCtrlAbsolute",
        "PTZManualCtrl/ZoomLevelRange",
        "PTZMasterSlaveTrace/LinkedTrackingAdvancedCfg",
        "PTZPreset/AutoCruisingParams",
        "PTZTrace/AutoTraceParams",
        "Parking/ParkingRuleParams",
        "PetInteraction/LaserFunnyPetMode",
        "PetInteraction/PetVoiceBroadcastCfg",
        "PowerMgr/BatteryDetails",
        "RGBLightCtrl/ProjectionLampCfg",
        "RGBLightCtrl/RGBLightEnable",
        "RecordStorage/RecordCompressionParams",
        "RecordStorage/RecordMode",
        "SensorLight/AmbientLightEnabled",
        "SensorLight/RadarFMCfg",
        "SoundSetting/MuteEnabled",
        "SoundSetting/MutePlan",
        "SoundSetting/PromptParam",
        "SoundSetting/PromptToneVolume",
        "SoundSetting/RingtonesList",
        "SoundSetting/SoundPlan",
        "SupplementLightMgr/ImageSupplementLightEventIntelligenceModeParams",
        "SupplementLightMgr/ImageSupplementLightModeSwitchParams",
        "SweeperMgr/VoiceAssistantCfg",
        "SystemMaintenance/NetworkStatus",
        "TimingRecord/ScheduleRecordParams",
        "VehicleDetections/VehicleDecetionBasicParam",
        "VehicleDetections/VehicleTraceSwitch",
        "VehicleMatch/VehicleMatchParams",
        "VideoAdjustment/ImageFlip",
        "VideoAdjustment/ImageShowCfg",
        "VideoIntercomTargetTracking/TargetTrackingParams",
        "VideoMotionDetection/VMDCfg",
        "WarningLightMgr/WarningLightStatus",
        "WifiStatus/NetStatus",
        "WirelessDial/DialLinkStatusList",
        "WirelessDial/DialSMSAutoSwitchParams",
        "WirelessRouterMgr/MeshTopologySwitch",
    ]
)
_FIELDS = frozenset(
    [
        "enabled",
        "status",
        "type",
        "mode",
        "recordMode",
        "defogMode",
        "supplementLightSwitchMode",
        "gainEnabled",
        "hdrSwitchEnabled",
        "WDRLevel1",
        "trackingTakeoverEnabled",
        "trackZoomEnabled",
        "door",
        "lock",
        "signal",
        "level",
        "volume",
        "brightness",
        "sensitivity",
        "switch",
        "state",
    ]
)
_CODES = (
    "alert_type_code",
    "subType",
    "analysis_type",
    "leave_event_code",
    "device_event_code",
    "system_event_code",
    "smart_type",
    "metadata_type",
    "calling_type",
    "calling_status",
)

type Description = dict[str, int | str]


def _number(value: object) -> int | None:
    """Allow bounded protocol numbers, never identifiers or arbitrary text."""
    if (
        isinstance(value, str)
        and len(value) <= 5
        and value.isascii()
        and value.isdecimal()
    ):
        value = int(value)
    return value if type(value) is int and 0 <= value <= 65535 else None


def _kind(value: object) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    if isinstance(value, str):
        return "string"
    return "null" if value is None else "number"


def _label(salt: bytes, identity: tuple) -> str:
    return hashlib.blake2s(
        repr(identity).encode("utf-8"), key=salt, digest_size=6
    ).hexdigest()


def _property(ext: dict, salt: bytes) -> str:
    """Name only fixed protocol keys; correlate other keys within one window."""
    domain, key = ext.get("domain"), ext.get("key")
    if not isinstance(key, str) or not key.strip() or len(key) > 128:
        return "invalid"
    if "domain" not in ext:
        if key in ("defence_setting", "power_status", "lock_status"):
            return key
        number = _number(key.removeprefix("switch_"))
        if number and number <= 9999 and key == f"switch_{number}":
            return f"switch_{number}"
    elif not isinstance(domain, str) or not domain.strip() or len(domain) > 128:
        return "invalid"
    elif (
        "/" not in domain
        and "/" not in key
        and (pair := f"{domain}/{key}") in _PUBLIC_FEATURES
    ):
        return pair
    return f"property_{_label(salt, (domain, key))}"


def _status_fields(ext: dict, salt: bytes) -> Description:
    version = ext.get("version", "missing")
    description: Description = {
        "version": version if version in ("v3", "v4", "missing") else "other",
        "property": _property(ext, salt),
    }
    if "value" not in ext:
        return description
    value = ext["value"]
    description["value_type"] = _kind(value)
    if isinstance(value, dict):
        description["fields"] = ",".join(
            sorted(
                f"{key}:{_kind(value[key])}"
                for key in islice(value, 32)
                if key in _FIELDS
            )
        )
        description["field_count"] = min(len(value), 32)
    return description


@dataclass(frozen=True, slots=True)
class Observation:
    """A callback projection. Private bytes are never part of a row or log."""

    window: bytes = field(repr=False)
    received: float
    serial: str | None = field(repr=False)
    description: Description
    unknown: bool
    sample: bytes | None = field(repr=False)


def _sample(event: dict) -> bytes | None:
    """Snapshot before HA can add device_id; never save partial or invalid JSON."""
    try:
        raw = json.dumps(event, separators=(",", ":"), allow_nan=False).encode("ascii")
    except RecursionError, ValueError, TypeError:
        return None
    return raw if len(raw) <= _MAX_BYTES else None


def _describe(event: dict, salt: bytes) -> tuple[str | None, Description, bool]:
    ext = event.get("ext")
    if not isinstance(ext, dict):
        return (
            None,
            {"family": "invalid_ext" if "ext" in event else "missing_ext"},
            True,
        )
    serial = ext.get("device_serial", ext.get("deviceSerial"))
    summary = summarize_notification(
        event,
        target_serial=serial if isinstance(serial, str) else "",
        include_structure=True,
    )
    family = summary.get("x-type", _number(ext.get("channel_type")))
    details: Description = {"family": family if family is not None else "other"}
    kind = ext.get("x-type")
    if family == "other" and isinstance(kind, str) and 0 < len(kind) <= 128:
        details["family"] = f"json_{_label(salt, (kind,))}"
    if summary["target"] != "match" or not isinstance(serial, str) or len(serial) > 32:
        details["identity"] = str(summary.get("reason", "invalid"))
        if isinstance(ext.get("raw_fields"), list):
            details["opaque_fields"] = min(len(ext["raw_fields"]), 32)
        return None, details, True
    channel = _number(ext.get("localIndex" if family == "devStatus" else "channel_no"))
    if channel is not None:
        details["channel"] = channel
    if family == "devStatus":
        details.update(_status_fields(ext, salt))
        # Only routing knows whether the setting and its scope were recognized.
        return serial, details, False
    for key in _CODES:
        if (code := _number(summary.get(key))) is not None:
            details[key] = code
    # Forwarded is not equivalent to classified. Preserve generic codes until
    # the integration has an evidenced semantic mapping for them.
    alarm_code = details.get("alert_type_code")
    known = (
        family == 1
        and (alarm_code == 10002 or intercom_event_type(alarm_code) is not None)
        and details.get("subType") in (None, 0)
    )
    return serial, details, not known


@dataclass(slots=True)
class _Row:
    """One account-local signature; no event timeline."""

    index: int
    serial: str | None = field(repr=False)
    description: Description
    outcomes: Counter[str] = field(default_factory=Counter)
    first: int = 0
    last: int = 0


class PushDiscovery:
    """One optional window, owned by the HA loop except for worker projection."""

    def __init__(self) -> None:
        """Start disabled. No tasks, files or subscriptions."""
        self._window: tuple[bytes, bool] | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._rows: dict[tuple, _Row] = {}
        self._samples: OrderedDict[int, list[tuple[int, bytes]]] = OrderedDict()
        self._sample_bytes = 0
        self._counts: Counter[str] = Counter()
        self._started = self._ended = 0.0
        self._private = False

    @property
    def has_report(self) -> bool:
        """Whether to include the listener's extra aggregate transport counters."""
        return self._timer is not None

    def start(self, minutes: int, *, private: bool) -> bool:
        """Start a fresh capture without extending or replacing a running one."""
        if self._window is not None:
            return False
        self.clear()
        self._started = monotonic()
        self._private = private
        self._timer = asyncio.get_running_loop().call_later(minutes * 60, self.stop)
        self._window = (secrets.token_bytes(16), private)
        return True

    def stop(self) -> None:
        """Freeze the report and automatically forget it one day later."""
        if self._window is not None and self._timer is not None:
            self._window = None
            self._ended = monotonic()
            self._timer.cancel()
            self._timer = asyncio.get_running_loop().call_later(
                _RETENTION_SECONDS, self.clear
            )

    def clear(self) -> None:
        """Reject in-flight callbacks and erase both stores, including on unload."""
        self._window = None
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._rows.clear()
        self._samples.clear()
        self._sample_bytes = 0
        self._counts.clear()
        self._private = False

    def observe(self, event: dict) -> Observation | None:
        """Project once on the worker, before filtering, deduplication or HA edits."""
        window = self._window
        if window is None:
            return None
        salt, private = window
        serial, description, unknown = _describe(event, salt)
        return Observation(
            salt,
            monotonic(),
            serial,
            description,
            unknown,
            _sample(event)
            if private and (unknown or description["family"] == "devStatus")
            else None,
        )

    def record(
        self,
        obs: Observation,
        outcome: str,
        *,
        in_inventory: bool,
        report: SettingReport | None = None,
    ) -> None:
        """Count each delivery once, including rejects and coalesced reports."""
        if self._window is None or self._window[0] != obs.window:
            return
        self._counts["observed"] += 1
        description = obs.description
        serial = obs.serial
        if serial is not None and not in_inventory:
            serial = None
            description = {
                "family": description["family"],
                "identity": "not_in_inventory",
            }
        elif report is not None:
            description = {**description, "setting": report.setting}
        key = serial, tuple(description.items())
        if (row := self._rows.get(key)) is None:
            if len(self._rows) >= _MAX_ROWS:
                self._counts["overflow"] += 1
                return
            row = self._rows[key] = _Row(len(self._rows) + 1, serial, description)
        elapsed = max(0, int(obs.received - self._started))
        if not row.outcomes:
            row.first = elapsed
        row.last = elapsed
        row.outcomes[outcome] += 1
        if not self._private or not (
            obs.unknown
            or (report is not None and report.unlisted_switch is not None)
            or outcome in ("unmapped", "invalid", "scope_mismatch", "not_camera")
        ):
            return
        if obs.sample is None:
            self._counts["sample_skipped"] += 1
            return
        samples = self._samples.setdefault(row.index, [])
        self._samples.move_to_end(row.index)
        # Keep the first and most recent whole callback per row. Evict
        # least-recently observed groups, not fragments of a JSON message.
        if len(samples) == 2:
            self._sample_bytes -= len(samples.pop()[1])
        samples.append((elapsed, obs.sample))
        self._sample_bytes += len(obs.sample)
        while self._sample_bytes > _SAMPLE_BUDGET:
            _, evicted = self._samples.popitem(last=False)
            self._sample_bytes -= sum(len(raw) for _, raw in evicted)
            self._counts["sample_evictions"] += 1

    def private_samples(self) -> dict[str, Any]:
        """Return independent copies to the private admin action, never diagnostics."""
        return {
            "active": self._window is not None,
            "private_capture": self._private,
            "samples": [
                {"row": index, "offset_seconds": offset, "message": json.loads(raw)}
                for index, samples in self._samples.items()
                for offset, raw in samples
            ],
        }

    def snapshot(self, aliases: dict[str, str]) -> dict[str, Any] | None:
        """Export only fixed metadata and counts; private bytes are inaccessible here."""
        if self._timer is None:
            return None
        active = self._window is not None
        return {
            "active": active,
            "duration_seconds": max(
                0, int((monotonic() if active else self._ended) - self._started)
            ),
            "private_capture": self._private,
            "sample_count": sum(map(len, self._samples.values())),
            "counts": dict(self._counts),
            "rows": [
                {
                    "row": row.index,
                    "device": aliases.get(row.serial or "", "unattributed"),
                    **row.description,
                    "first_seconds": row.first,
                    "last_seconds": row.last,
                    "outcomes": dict(row.outcomes),
                }
                for row in self._rows.values()
            ],
        }
