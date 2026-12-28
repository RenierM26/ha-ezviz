# Integration architecture and ownership

Baseline: merged flow modularity PR #241 (`26a7dd9`), HA 2026.10.4+, published SDK 2.2.0+.
This describes current contracts; it is not a proposal to replace working owners.

## Boundaries

| Concern | Owner | Contract |
| --- | --- | --- |
| Vendor authentication, HTTP fallback, push protocol, device rendering | `pyezvizapi` | HA consumes published SDK APIs; no copied vendor routing/auth implementation. SDK success is not proof of physical operation. |
| Initial login/MFA/reauth, options and migration forms | `config_flow.py`, `options_flow.py`, `camera_flow.py`, `flow_validation.py`, `migration.py` | Preserve step IDs, HTTP-serializable forms, config-entry identity, migrations and retryable storage errors. |
| Installation identity, staged login, canonical token snapshot | `tokens.py` | Acknowledge durable private Store writes; retain opaque SDK fields, shared locks and revisions; reject stale writers. |
| Committed per-camera options and key changes | `credentials.py` | Serialize device operation and local commit; reject conflicting edits; do not resurrect removed entries. |
| Account polling, accepted inventory and command executor ownership | `coordinator.py`, `workers.py` | One shared poll owner; retain pending work through cancellation/unload; native tests block network/DNS. |
| Alarm ordering and replay | `alarm_state.py` | Keep independent camera and lens image histories. Motion-trigger deduplication is separate from image revisions and lens events. |
| Push start, retry, fatal classification, status readback hints and cached event projection | `mqtt.py`, `device_status.py` | Polling remains independent; authenticate only for actual auth failures; never read lock-held SDK diagnostics on the event loop. |
| Account lifetime and cleanup | `RuntimeCleanup`, `entry.runtime_data` | Stop push and outstanding work before closing HTTP; retain ownership when foreground unload times out or cleanup fails. |
| Entity presentation and actions | Canonical HA platform modules | Preserve unique IDs/action names; use shared availability, cached observations and safe errors rather than guessing permissions. |
| Shared availability and inventory commands | `availability.py`, `inventory.py`, `entity.py` | Offline/missing/stale state is not available; no optimistic plug state update before accepted polling. |
| Images, media and proxy requests | `image.py`, `camera.py`, `media_source.py`, `views.py` | Respect account ownership; execute blocking CPU/network boundaries appropriately; serialize stream creation/removal. |
| Diagnostics and repairs | `diagnostics.py`, `repairs.py`, `errors.py` | Export allowlisted cached metadata without secrets; permission/timeouts do not automatically imply reauth or unsupported hardware. |

## Alarm images and references

Each account coordinator owns an `AlarmState`. It passes the accepted poll
and validated pushes to this helper, which has no HA dependencies. A newer
poll can retire pushed images even when no viewer is open. A delayed push
for another lens can still be useful without changing the camera's Last
Motion image. HA listener updates, lens notifications and intercom delivery
stay outside the helper.

Concurrent Last Motion viewers with the same alarm request share the fetch
and SDK record decode only while the request is in flight. A change of URL,
push channel or layout starts a new revision even at the same timestamp
with a missing or reused message ID. Per-entity cache counters can coincide
across lenses, so they cannot identify the picture on their own. Each viewer
selects its own channel and rejects stale results before caching a frame.
Manual captures, legacy polls and camera previews keep their own paths.

The coordinator indexes registered media references in both directions.
Browsing may register an image; resolving an identifier may only look it up.
Neither duplicate registration nor resolution refreshes a reference's age.
The oldest record and its reverse entry expire together at the 1,024-record
limit. A lookup does not replace account, camera or lens validation.

## Camera setting notifications

Channel-99 raw callbacks can arrive even if the SDK cannot attribute an alarm.
Require the embedded device ID and any aliases or envelope ID to agree before
scheduling a settings refresh, publishing a bus event or merging an alarm.
The coordinator also validates supplied identities against its target camera.

Use **Developer tools → Events** to listen for `ezviz_device_status_event`.
For example, a camera reporting all-day recording may produce this event:

```yaml
event_type: ezviz_device_status_event
data:
  device_id: "<Home Assistant device ID>"
  channel: 0
  setting: all_day_recording
  enabled: true
```

Filter on `device_id`, `channel` and `setting`. Each event includes either
`enabled` (a boolean) or, for a mode, `value` (one of the strings below).
Only `iot_wdr` also includes `level` (an integer from 0 to 100).
No serial, account ID, arbitrary property name, schedule or image URL is
included. Channel `0` means device-wide. A positive channel must match
an unambiguous video resource in that camera's current inventory. It is
the reported local index, not a guess about which physical lens changed.
Only enabled, registered devices in the receiving entry's camera inventory
can fire this event.

**What actually arrives?** The [SDK's device observations](https://github.com/RenierM26/pyEzvizApi/blob/v3.1.0/docs/channel99-evidence.md)
include Channel-99 switches 1, 3, 10, 22, 29 and 702, plus the indicator
feature and alarm notification setting. The H9c also reported 21, 31,
32, 38 and 42 during an indicator test; those switches were not individually
toggled. The tables below describe what the handler accepts, **not** a
guarantee of delivery. For example, changes to microphone volume and
notification cooldown did not produce matching reports in those tests.

### Switch and defence reports

An unqualified `switch_N` report (v3 or no version) needs a JSON boolean,
not `0`, `1` or a string. These are the event names for all 45 switch IDs
in SDK 3.1.0. A switch label is not a capability or a new entity.

| ID | Setting | ID | Setting | ID | Setting |
| ---: | --- | ---: | --- | ---: | --- |
| 1 | `voice_prompt` | 22 | `sound` | 301 | `flicker_light_on_movement` |
| 2 | `stream_adaptive` | 23 | `baby_care` | 303 | `alarm_light` |
| 3 | `status_led` | 24 | `logo` | 305 | `pir_motion_activated_light` |
| 4 | `intelligent_analysis` | 25 | `motion_tracking` | 306 | `tamper_alarm` |
| 5 | `log_upload` | 26 | `channel_offline_notify` | 451 | `switch_451` |
| 6 | `defence_plan` | 29 | `all_day_recording` | 458 | `switch_458` |
| 7 | `privacy` | 32 | `auto_sleep` | 600 | `outlet_power_recover` |
| 8 | `sound_localization` | 34 | `roaming_status` | 604 | `wdr` |
| 9 | `cruise` | 35 | `device_4g` | 611 | `chime_indicator_light` |
| 10 | `infrared_light` | 37 | `alarm_remind_mode` | 617 | `distortion_correction` |
| 11 | `wifi` | 39 | `outdoor_ringing_sound` | 650 | `follow_movement` |
| 12 | `wifi_marketing` | 40 | `intelligent_picture_quality` | 651 | `cruise_tracking` |
| 13 | `wifi_status_light` | 41 | `human_activated_light` | 700 | `partial_image_optimize` |
| 14 | `plug` | 101 | `doorbell_talk` | 701 | `auto_zoom_tracking` |
| 21 | `sleep` | 200 | `people_detection` | 702 | `logo_watermark` |

For example, filter on `setting: sleep` and `enabled: true` for switch 21.
IDs 451 and 458 retain numeric labels: a boolean doesn't identify a
detection mode or mean a door was unlocked. For other, **unlisted** IDs
(1–9999), the event uses a numeric label such as `switch_31` only if
the camera's latest raw `SWITCH` inventory contains a binary row for
that ID on the same channel. An unscoped row counts only for channel 0.
The flattened switch list and capability flags do not qualify.

Separately, unqualified `defence_setting.status` (v3 or no version,
channel 0, integer 0 or 1) produces `alarm_notification` with `enabled`.
This is not motion detection or Do Not Disturb.

### V4 feature reports

These 21 domain/key pairs require an exact match, including the channel
and JSON value types. “Video 1” means a reported video resource with local
index 1, not the first item in a list. Do not infer a second lens or a
writable control. Only the main indicator has a confirmed v4 push example
here. The other formats come from SDK and Android property contracts and
offline replays, not confirmed delivery. For example, on one H9c the
shared feed reported recording changes via switch 29, not `RecordMode`.

| Channel | Domain/key | Setting | Event field |
| --- | --- | --- | --- |
| 0 | `IndicatorLight/IndicatorLightCfg` | `status_led` or `indicator_night_mode` | Boolean `enabled` with `mode` equal to `lightKeepOn` or `nightMode`, respectively |
| Video | `SupplementLightMgr/ImageSupplementLightModeSwitchParams` | `intelligent_fill_light` or `night_fill_mode` | Bare boolean field `enabled`, or Video 1 mode as described below |
| Video | `ImageAdjust/MultiCameraColorBalanceSwitch` | `multi_camera_color_balance` | Boolean `enabled` |
| Video 1 | `SoundSetting/SoundPlan` | `alarm_sound_plan` | Boolean `enabled`; no schedule contents |
| Video | `ImageAdjustment/WideAngleMode` | `wide_angle_mode` | `enabled` from integer `type` 0 or 1 |
| Video | `RecordStorage/RecordMode` | `recording_mode` | `value`: `event`, `all_day` or `pre_roll` from `event`, `allDay` or `preRolling` |
| Video | `LensCleaning/DefogCfg` | `lens_defog` | `value`: `off` when disabled, otherwise `auto` or `on` from `defogMode` `auto` or `open` |
| Video 1 | `AudioMgr/MicAdaptive` | `microphone_auto_gain` | `enabled` from boolean `gainEnabled`, not microphone volume |
| Video 1 | `AudioMgr/AudioSourceEnhancement` | `audio_source_enhancement` | Boolean `enabled` |
| Video 1 | `AudioMgr/DirectionalPickup` | `directional_pickup` | Boolean `enabled` |
| Video 1 | `SoundSetting/MutePlan` | `mute_schedule` | Boolean `enabled`, not the current mute state |
| Video 1 | `ImageExposure/AntiBandingParams` | `anti_banding` | Boolean `enabled`, not a frequency |
| Video 1 | `ImageEnhance/LowLightImageEnhanceCfg` | `low_light_enhancement` | Boolean `enabled` |
| Video 1 | `FillLight/NightVisionAdaptMode` | `adaptive_night_vision` | Boolean `enabled` |
| Video 1 | `ImageBacklight/WDR` | `iot_wdr` | `enabled` from `hdrSwitchEnabled` (`open` or `close`) and `level` from integer `WDRLevel1` (0–100); both required |
| Video 1 | `RecordStorage/RecordCompressionParams` | `smart_compression` | Boolean `enabled` |
| Video 1 | `VehicleDetections/VehicleTraceSwitch` | `vehicle_tracking` | Boolean `enabled` |
| Video 1 | `PTZMasterSlaveTrace/LinkedTrackingAdvancedCfg` | `linked_tracking_takeover` | `enabled` from boolean `trackingTakeoverEnabled` |
| Video 1 | `PTZTrace/AutoTraceParams` | `tracking_zoom` | `enabled` from boolean `trackZoomEnabled`, not tracking itself |
| Video 1 | `SensorLight/RadarFMCfg` | `radar_interference_suppression` | Boolean `enabled`; not the door lock property at index 0 |
| Video 1 | `EnergySaving/WakeupStrategyCfg` | `timed_wakeup` | Boolean `enabled`, not the interval or current power state |

**Lighting modes:** Only `lightKeepOn` shares an event with v3 switch 3.
An absent or unrecognized indicator mode cannot identify the control.
For fill light, a boolean without `supplementLightSwitchMode` remains a
binary report. When that field is present, only these Video 1 combinations
produce `night_fill_mode`: false + `irLight` → `off`, true + `irLight` →
`infrared`, true + `eventIntelligence` → `smart`. No second binary event
is emitted. Unknown combinations do not trigger a setting automation.

For example, a change from infrared to smart fill light can fire this
event even though the light stayed enabled:

```yaml
event_type: ezviz_device_status_event
data:
  device_id: "<Home Assistant device ID>"
  channel: 1
  setting: night_fill_mode
  value: smart
```

The SDK documents the separate [indicator controls](https://github.com/RenierM26/pyEzvizApi/blob/v3.1.0/docs/pagelist-state.md#indicator-daylight-picker-and-global-night-mode)
and [image modes](https://github.com/RenierM26/pyEzvizApi/blob/v3.1.0/docs/image-controls.md).
The IoT WDR report is not the legacy `wdr` switch 604. Changes in level
alone pass through even while the reported enable flag stays the same.

### Timing and state

The handler suppresses identical reports for the same device, channel
and setting for one second after emission. This combines paired H9c LED
reports in either order. A different value passes immediately. Each entry
keeps at most 256 device/channel/setting combinations.

This is a **report**, not proof of a transition or a successful command.
Reports can repeat or be missed. Only the account's Channel-99 notifications
are available, not all camera-to-cloud MQTT traffic. A supported report for
a known camera also requests an earlier account poll. The pushed value never
overwrites a lens, creates a capability or marks a device healthy. Entity
state comes from the poll and may still be stale when the event fires.

The first hint requests the existing delayed setting readback (normally
two seconds, subject to HA coordinator throttling). A burst shares one
deadline; a write still gets its full propagation delay. Reports arriving
during readback can queue one trailing refresh. Missing, unsupported or
ambiguous reports leave normal polling in charge. Device status payloads
are not published as `ezviz_push_event` alarms, even with both serial aliases.

## Push discovery boundaries

[Discovery](troubleshooting.md#discover-unknown-push-messages) observes the
existing SDK callback before HA routing and records the outcome on the HA
event loop. A new window has a fresh random key; queued work from an old
window cannot enter a new report. The diagnostics serializer uses only
bounded protocol numbers, fixed labels, temporary aliases, types and
counters. Account aliases are assigned at export. Device downloads omit
the discovery report.

Private capture is a separate choice. Only its admin action returns the
original decoded JSON, never the diagnostics serializer. Unmapped, malformed,
out-of-scope and unlisted numeric settings qualify, including inventory-backed
fallbacks. For other notifications, recognized family-1 code 10002 and SDK
intercom codes with absent or zero subtype are excluded. Other families,
subtypes and unattributed messages can be sampled even if the existing raw
event is forwarded. This is a sampling rule, not an alarm classification.
No new message is published on either event bus. The listener continues to use
the same filter, inventory checks and one-second setting coalescer.

## Startup and shutdown

1. Setup consults retained cleanup ownership. It must not create another client
   while a previous owner's cleanup remains incomplete.
2. Load private credentials and stable installation identity; create the SDK
   client, coordinator and cleanup owner; attach `entry.runtime_data`.
3. Validate authentication and perform the first shared refresh. Forward HA
   platforms, then start push in the background. Setup failures stop owned work.
4. Successful unload stops the runtime after platforms unload. The foreground
   wait is bounded, but pending work/cleanup still has an owner.
5. Removal waits for token-producing work to finish before deleting private
   credentials. Transient deletion failures retain the same critical task and
   persistence owner for retry. Shared account identity used by a replacement
   cloud entry is not deleted by old-entry cleanup.

`hass.data` exceptions are intentional and line-scoped: instance-wide view
registration, retained `_runtimes`, pre-entry `_identity_stores`, and shared
`_token_stores`. Initial flows do not yet have `entry.runtime_data`; retained
locks/revisions and cleanup outlive its clearing. Platforms and request handlers
use `entry.runtime_data` for normal entry-owned state. Do not remove these anchors
without a replacement lifetime contract and race regressions.

## Entity lifetime is not account lifetime

HA can remove and re-add the same entity object on a registry rename. Camera
removal fences must reset on add; stopped streams are discarded under their
lifecycle lock and recreated with current preferences. Siren timers retain their
original monotonic expiry across re-add, not a new full minute. Cancelled/queued
callbacks and commands from a prior lifetime must not write to re-added entities.

## Refactoring guardrails

- Keep `ezviz_cloud`, config-entry identity/version migration, entity unique IDs,
  action/event names, option keys and private credential ownership stable.
- Keep canonical HA entry points in their expected files. Extract cohesive
  internal helpers rather than hiding every platform in a generic factory.
- Test actual producer contracts: SDK 2.2.0 retains stale camera projections;
  setting `coordinator.data = {}` is not evidence of inventory disappearance.
- Test real restoration/registry transitions, not only mocked add/remove hooks.
- Do not broaden the documented built-in EZVIZ dependency-conflict exception.
- Report configured, SDK-accepted, HA-reported and physically observed outcomes
  separately. Offline qualification does not establish live cloud/device behavior.

See [SDK/HA state boundary](state-boundary.md), [flow module boundaries](flow-modularity.md), [lifecycle audit and evidence](lifecycle-audit.md), [overhaul backlog](overhaul-backlog.md) and [test responsibilities](../tests/README.md).
