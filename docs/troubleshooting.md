# Troubleshooting and support

For the unreleased development line; see [release status](../README.md#release-status).
Separate **cloud polling**, **push**, **local RTSP**, **image decryption** and
**action permission** before changing credentials or restarting devices.

## Start with cached health

Open **Settings → Devices & services → Ezviz(Beta)** and use the entry menu's
**Download diagnostics**. Device diagnostics are also available from a device
page. Downloading uses cached information only: it does not poll EZVIZ, wake a
camera, read private credentials from disk or test a stream.

Check polling success, snapshot age, per-device `present`/`current`/`available`,
push state/fatal category, and pending cleanup. Stale rows can remain after a
missing-device/render failure. `online` or a retained old value alone does not
establish current availability. `null` is unknown, not proof of unsupported
hardware. `verified_binary_state_available` describes a qualified reading's
availability, not the actual contact/water state.

Reports label devices `device_N` locally to the export and omit integration-level
names, serials, addresses, account IDs, credentials, tokens, media URLs, raw vendor
payloads and exception text. HA adds its own system/manifest envelope and filename
(which can include a device's HA name). Review the complete download before
sharing it. An unloaded entry returns minimal runtime status, not fresh health.

## Push delivery

For a one-off check, download diagnostics and look under `push`. To track
changes over time, open **Settings → Devices & services → Entities**, include
disabled entities and filter by the integration. Seven **disabled-by-default**
diagnostic sensors belong to the account entry, not to individual cameras.
Enabling any of them starts one shared local read every 15 seconds. It does
not contact EZVIZ or change the camera poll interval.

- **Push connection** reports the SDK listener state. Connected does not
  guarantee that notifications are arriving. A quiet camera is not evidence
  of a broken connection.
- **Push messages received** and **Push messages decoded** count SDK traffic,
  including messages that do not become Home Assistant events. If received
  rises without decoded, check **Push decode errors**. If decoded rises but
  events are missing, check **Push callback errors** and the device's
  notification settings. The download also includes callback attempts.
- **Last push notification** is when HA last forwarded an `ezviz_push_event`,
  not the camera's alarm time. It includes repeats, but not device status
  messages or conflicting device IDs. It stays `unknown` until the first
  such event. Downloads give only its age in seconds, when known.
- **Device status reports** use the separate [`ezviz_device_status_event`](architecture.md#camera-setting-notifications).
  Listen under **Developer tools → Events** and check the channel. Switches
  report `enabled`; modes report `value`. A camera may expose a setting in
  the app without forwarding it to your account. Unlisted switches need a
  matching inventory row; a lens report needs an unambiguous video channel.
  The diagnostics download includes `push.unhandled_status_reports` when
  nonzero. It counts SDK-validated properties for known cameras that do not
  match a supported setting, channel, version, domain or value shape. It
  counts reports, not unique settings. The counter resets with the handler;
  it stores no property names, values or payloads.
  For v4 reports with a domain but no matching mapping (including an
  unsupported channel or value format), `push.unmapped_v4` breaks down
  counts by four fixed property labels: `battery_status`, `laser_switch`,
  `object_removal`, and `intercom_target_tracking`. Other unmatched values
  count only by JSON type: `other_object`, `other_array`, `other_boolean`,
  `other_number`, `other_string` or `other_null`. Only nonzero counts appear.
  A recognized mapping rejected later by the inventory check contributes
  only to the overall total. These counts do not identify a camera, prove
  a feature is enabled, trigger a refresh or fire an event.
- **Push reconnect attempts** counts SDK connection attempts after the first,
  not HA's startup retries. Listener totals can reset on reload. A missing
  count is `unknown`, not zero.

An older image push does not roll back a newer camera alarm, even if
the newer image has no lens number or layout. If the camera timezone is
missing or unrecognized, a poll can show host time while a push shows
camera time. HA does not order those two wall clocks against each other.
It can still order pushes from the same camera and compare absolute times
such as UTC timestamps or times with explicit offsets.

Last Motion and the lens preview keep the pushed picture if the poll
hasn't advanced. When the two clocks can't be compared, HA checks for
progress against the poll timestamp it saw when the push arrived. If the
poll switches between host and camera time, the first reading on the new
clock sets a new baseline. The clock change alone doesn't replace a picture.

Last Motion and each lens separately remember up to 64 distinct image
message IDs at their latest push timestamp, in memory only. If A and B
arrive at the same time and a newer poll replaces them, replaying either
ID cannot restore the old picture, even with a refreshed URL or a change
in camera timezone. A new ID at that time or the same ID at a later time
can still supply a new picture. A lens can fall back to its own push if
the poll has no view for it.

A new push can reuse the previous alarm's URL and lens layout. Last Motion
fetches the new JPEG on the next request, even if only the message ID
changed at the same timestamp. Repeated reads, identical pushes and
timestamp-only updates between ordinary polls reuse the cached JPEG.
A download from a previous alarm cannot populate the new alarm's cache.

Once a poll clears motion, a repeat of the same camera's message ID and
timestamp can update details of a still-current picture without triggering
motion again.
HA retains the original camera time as well as the normalized instant
when available, so gaining or losing timezone information does not turn
a replay into a new alarm or let an older push replace the image.
This check remembers the last 1,024 distinct motion triggers with a usable
ID and timestamp per account entry, in memory only. A different ID at the
same time can still trigger motion. Raw `ezviz_push_event` deliveries are
not deduplicated; lens and intercom events are handled separately.

## Discover unknown push messages

Discovery is **off by default**. It observes the existing Channel-99 listener
for **one loaded account**. It does not log in again, subscribe to new topics,
write camera settings or turn unknown messages into automation events.

1. As an administrator, open **Developer tools → Actions** and select
   **EZVIZ Cloud: Manage push discovery** (`ezviz_cloud.push_discovery`).
   Choose the account and **Start summary only** (`start`), or **Start with
   private unknown messages** (`start_with_samples`) to keep examples too.
   The default is 60 minutes; choose 1–10,080 minutes (up to seven days).
2. Note the model, firmware, lens and approximate time of each observation.
   Try one setting at a time and compare both directions. A camera can report
   two different modes with the same `enabled` flag. Compare a fresh poll and
   watch for paired reports instead of assuming each one means a new change.
3. Use **Stop and keep report** (`stop`) or wait for the duration to expire.
   Download **account** diagnostics (not device diagnostics). Look under
   `push_discovery`. Match `device_N` to the same download's `devices` list.
4. **Only if you opted into private examples**, run **Get private unknown
   push samples** (`ezviz_cloud.get_unknown_pushes`) for that account in
   Developer tools. Match each response's `row` to the summary and inspect
   its `message` locally. Reading does not clear the samples.
5. Run **Clear and stop** (`clear`) to erase both stores. A new start replaces
   a stopped report, not a running one. Everything is kept in RAM and cleared
   on unload, restart, or 24 hours after capture ends. Retrieve before reloading.

**Keep the private response private.** It can contain device or account IDs,
addresses, access tokens, signed image links, names, schedules or other personal
data. Do not post it on GitHub, paste it into chat, or use the action in
automations or scripts that can retain traces. Use synthetic examples when
sharing a new format. Review even the summary before sharing: it reveals device
features and approximate activity. Neither action accepts anonymous or ordinary
user requests.

### Reading the report

- Rows count decoded callbacks before filtering. The `family` is an SDK
  notification layout (CSV number or JSON type), **not** a broker topic.
  `channel` is the reported lens or device index; zero is not the same as
  an absent channel. An unattributed record is not assigned to a camera.
- Known schema labels, field types, family-specific codes, first/last offsets
  (seconds since start) and outcome counts help distinguish an unsupported
  setting from a duplicate or rejected channel. An opaque `property_…` or
  `json_…` label is comparable only within that session. A property name
  alone does not prove support. A forwarded alarm can still have an unknown code.
- Up to 256 distinct rows are retained. `counts.overflow` counts further
  deliveries that would need a new row. In private mode the first and latest
  complete messages per unknown row are kept within **1 MiB of JSON per account**,
  at most 16 KiB per message. The least recently used sample groups are evicted
  first. `sample_evictions` counts displaced sample groups;
  `sample_skipped` counts oversize or unserializable examples. No truncated JSON
  is returned. Only nonzero counts appear.
- These are the original **decoded SDK callbacks**, including any opaque
  `raw_fields`, before HA adds a device ID. They are not the original wire
  bytes. The SDK may already have parsed a CSV string, converted numbers or
  dropped extra fields. The additional `push.delivery` transport counters
  (direct, control, binary, unhandled and errors) cover the SDK listener's
  lifetime, **not** just this window. Traffic never forwarded by EZVIZ or
  discarded before the callback cannot be sampled here.

## Common symptoms

| Symptom | What it means / next check |
| --- | --- |
| HTTP 504/408 timeout, then normal recovery | Vendor/request timeout. If the next poll/status request succeeds, no restart or reauth is needed. Confirm current health rather than treating one error as permanent. |
| HTTP/API 403 on light/switch/other action | Permission rejection, not automatically expired credentials or proof of a shared device. Check the exact account and action in the EZVIZ app; see below. |
| Polling healthy, no real-time events | Push can be unavailable while polling continues. Polling does not recreate every `ezviz_push_event`. Check push diagnostics separately. |
| Push fatal category `authentication` | One HA reauthentication flow is requested; use HA's prompt for the same account. The cached fatal SDK worker is not retried indefinitely. |
| Push fatal category `storage` | Check HA configuration-volume permissions/free space, then reload once storage works. Login cannot fix a failed durable credential write. |
| Push fatal category `other` | Capture the safe error type/diagnostics, correct the cause and reload; do not repeatedly reauthenticate without an auth indication. |
| Entity unavailable but old values remain | A failed account poll, missing/stale device, unknown/offline status or shutdown can revoke availability without deleting registry identity. Check freshness and wait for a successful poll. |
| Integration still stopping / reload waits | An earlier SDK worker/cleanup still owns the client. Do not force-start a duplicate client or delete storage to bypass it; inspect pending cleanup. |
| API 2009 while fetching a verification credential | Vendor rejected that request. Better error reporting is not proof that this vendor limitation is fixed; check the same account/app capability and report the safe code. |

Push startup retry is an HA-level five-minute retry for nonfatal start failures;
the SDK also has its own session reconnect loop. Fatal failures pause automatic
HA retries. The foreground cleanup wait is bounded, but pending work retains an
owner and completes later; an arbitrary stuck OS thread cannot be forcibly killed
by this integration. A camera reboot is not the default recovery step.

## Shared-account permissions

Try the **same action under the same account** in the current EZVIZ app. If it
fails there too, the owner should inspect sharing permissions under
**Account → Family & Guests → shared device → guest account**, then save the
appropriate permission changes. See [EZVIZ's permission instructions](https://support.ezviz.com.au/support/solutions/articles/154000258681-how-to-edit-shared-permissions).

If it works in the app but HA gets a permission rejection, report the model,
account role, exact action and safe HTTP/API code. That can indicate an SDK
command/routing limitation; do not declare the hardware unsupported or disable
entities based solely on the rejection. SDK-accepted is also not physical-action
confirmation. Never send your guest/owner password, sticker code or key.

## Local RTSP and images

- Confirm that the exact model/firmware supports local RTSP and that HA can reach
  the discovered IP/playback port. A cloud-connected camera is not necessarily
  locally reachable, and battery-camera support is model-specific.
- Check the local username, selected verification/encryption credential and model's
  stream path. Cloud password, sticker code, video key and temporary MFA codes are
  different things. The [one-time probe's limits](setup.md#camera-settings) matter.
- A working stream does not prove the saved image-decryption key is correct;
  capture/last-motion images have a separate path. Capturing can wake a device.
- Do not disable encryption, delete/re-add the integration or repeatedly wake a
  battery camera just to troubleshoot one timeout. Preserve known working options.

## Reporting a problem

Include:

- Integration tag **and exact commit if testing main**, HA version, SDK version
  if known, model/firmware, owner/shared-account role and whether built-in EZVIZ
  is also configured. Manifest `0.2.0.25` alone cannot identify current main.
- The exact failed action and time/timezone, expected behavior, observed HA state
  and any separately observed physical/app outcome. State whether it recovered.
- Polling/push distinction and reviewed diagnostics; keep the safe HTTP/API code
  and exception type. Do not paste entire account responses or RTSP/media URLs.

If diagnostics are insufficient, enable debug logging from the integration menu,
reproduce once, then **disable debug logging** to download the log. Follow
[HA's current logging/diagnostics guide](https://www.home-assistant.io/docs/configuration/troubleshooting/#debug-logs-and-diagnostics).
Logs are not guaranteed to be as tightly redacted as integration diagnostics:
review them for identifiers, URLs and secrets before attaching a minimal excerpt.
Restore normal logging afterward. No global verbose HTTP/payload logging is
needed for an initial report.
