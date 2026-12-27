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
| Push start, retry, fatal classification, status readback hints and cached event projection | `mqtt.py` | Polling remains independent; authenticate only for actual auth failures; never read lock-held SDK diagnostics on the event loop. |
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

Filter by `device_id`, `setting` and boolean `enabled` in an event trigger.
Channel `0` means device-wide, not a lens. These four fields are the entire
event payload; no serial, account ID, raw property or image URL is included.

| Setting | Channel-99 report |
| --- | --- |
| `voice_prompt` | `switch_1` |
| `status_led` | `switch_3` or v4 `IndicatorLight/IndicatorLightCfg.enabled` |
| `infrared_light` | `switch_10` |
| `sound` | `switch_22` |
| `all_day_recording` | `switch_29` |
| `logo_watermark` | `switch_702` |
| `alarm_notification` | `defence_setting.status` (integer 0 or 1, not motion or Do Not Disturb) |

Switches and defence require v3 or no version and no domain. Switch values
and v4 `enabled` must be booleans. Only enabled, registered devices in the
receiving entry's camera inventory can fire the event. The handler suppresses
the same value for the same device and setting for one second after emission.
This combines paired H9c LED reports in either order. Opposite values pass
immediately. The cache holds at most 256 device/setting pairs per entry.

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
