# Optional EZVIZ entities

These entities use the existing account poll. There is no extra network scan or
per-device request to discover them. The integration can add them after setup
when the required data first arrives. New optional entities are disabled by
default: open **Settings → Devices & services → EZVIZ → Devices → [device]** and
enable the ones you need. Camera network diagnostics retain their existing IDs
and enabled-by-default policy, including when the first usable values arrive
after setup. Existing registry overrides are preserved.

On reload, the integration restores detector and network sensors already
registered to this config entry. It does not reuse their previous readings.
A new sensor still needs a valid observation before it can appear.

| Entity | What must be observed |
| --- | --- |
| **Connectivity** (binary sensor) | A current device record explicitly reporting EZVIZ online or offline. Offline displays as disconnected; a missing device, unknown code, render failure or failed account poll is unavailable, not disconnected. This measures what EZVIZ reports, not whether Home Assistant can reach the device over LAN. |
| **Network type**, **Wi-Fi SSID**, **Wi-Fi signal** | The relevant field must be present in the accepted poll. Signal needs a reported SSID and a whole percentage from 0 to 100; a negative value is not assumed to be dBm. Explicit Ethernet reports suppress cached SSID and signal. Bulbs, plugs and indoor monitors can report these through the same inventory. |
| **Contact/siren settings** (read-only diagnostics) | The SDK must report the actual property and a usable scalar. Contact reminders, gateway alarm settings and detection time; siren volume, duration, tamper and motion settings are kept as raw values. No units, binary alarm states or setter are inferred from those fields. An already registered sensor is `unknown` if a current, online detector no longer reports its setting. It is `unavailable` if the device or poll is unavailable. |
| **Human-activated light** (camera switch) | Light association mode 3 (`supportExt[297]`) and a known switch 41 state explicitly on channel 1, with no conflicting state on that channel. Cameras reported as shared with the account are excluded. Device-wide, unscoped and sibling-channel rows do not qualify. |

Human-activated light changes whether the camera links person detection to its
light. It does **not** turn the light on directly, start detection, or change the
existing PIR/flicker switches. The gate is checked again immediately before a
queued write. The only write is the SDK's modern channel-1 switch command: no
different channel or legacy route is tried if it fails. An acknowledgement does
not change the displayed value; the next successful observation does.

Outlet power-loss recovery is an optional configuration switch. Enabling it
can re-energize the outlet after an outage if the relay was previously on.
It requires an online plug advertising capability 189, explicit ownership
metadata, and an unambiguous switch 600 observation on channel 1. Sharing and
channel state are checked again before writing. The published SDK 3.0.0
preserves the plug's resource rows. Every row must name the same plug and
report `shareType` as integer `0` or `1`, or exactly `"0"` or `"1"`. Missing,
malformed or shared ownership blocks recovery even if the relay state is
known. The existing relay entity is unchanged.

## Automation compatibility

When EZVIZ reports Ethernet, existing camera Wi-Fi signal and SSID entities
become `unavailable` instead of displaying leftover wireless values. Without
an explicit Ethernet report, missing network type, SSID or signal readings
on a current online camera remain `unknown`, including after reload. Signal
also reads `unknown` without a usable SSID. IDs are unchanged. Review
automations that compare the old value or use a numeric threshold: guard for
a usable Wi-Fi state, or use the network type entity to detect Ethernet.

Alarm, call and offline notification switches retain their entity IDs and
controls, but are now `unavailable` when the corresponding raw setting is
missing or invalid. Offline notification `"0"` reads as off. Review automations
that relied on the previous fallback states and guard notification actions
against unavailable settings.

## What remains gated

- **Plug power/energy and detector controls:** require model evidence for the
  measurements and units, or the exact read/write route and allowed values. Do
  not turn observed detector configuration or raw alarm codes into controls.
- **Bulb brightness and color:** tracked separately in [#258](https://github.com/RenierM26/ha-ezviz/pull/258).
  Advertise only the modes that have both usable metadata and a verified writer.
- **Cellular and roaming switches:** a switch ID is not a permission, verified
  account route or recovery path if a camera disconnects. Leave them unexposed.

## Evidence

The Android 7.4.1.0421 and 7.6.1 light settings select switch 41 in mode 3,
and the write goes to channel 1. See the SDK's
[device switch reference](https://github.com/RenierM26/pyEzvizApi/blob/v3.0.0/docs/device-switches.md)
and [detector field reference](https://github.com/RenierM26/pyEzvizApi/blob/v3.0.0/docs/detectors.md).
The HA tests exercise real SDK poll rendering and Home Assistant registration
with synthetic devices. They check late discovery, loss of data, conflict and
sharing gates, queued writes, the exact SDK request and the absence of optimistic
state changes. This is not live device or firmware qualification.
